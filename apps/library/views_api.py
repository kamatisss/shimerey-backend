import os
import re
import secrets
from decimal import Decimal
import json
import logging
import time
import math
import datetime
from rest_framework.views import APIView
from rest_framework.throttling import ScopedRateThrottle, UserRateThrottle
from django.conf import settings
from django.views.decorators.csrf import csrf_exempt

logger = logging.getLogger(__name__)

def _haversine(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Return distance in metres between two GPS coordinates."""
    R = 6_371_000
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lng2 - lng1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    return R * 2 * math.asin(math.sqrt(a))


# Crew must be this close to a booking's GPS pin to clock in / check in there
SITE_RADIUS_M = 50


def _complete_tracker(booking, user, remarks):
    """Move the booking's project tracker to COMPLETED (creating it for legacy bookings)."""
    estimate = booking.design.total_cost if booking.design else 0
    tracker, _ = ProjectTracker.objects.get_or_create(
        booking=booking, defaults={'total_price': estimate, 'remaining_balance': estimate},
    )
    if tracker.status not in ('COMPLETED', 'CUSTOMER_FEEDBACK'):
        tracker.status = 'COMPLETED'
        tracker.save()
        ProjectHistoryLog.objects.create(
            project=tracker, status_reached='COMPLETED', trigger_user=user, remarks=remarks,
        )


# Why the office cancels (the dialog's choices). "Other" needs a note; the customer sees the reason.
CANCEL_REASONS = ('Customer asked to cancel', 'Customer can’t be reached', 'Outside our service area',
                  'Duplicate booking', 'Weather or site not ready', 'Other')


def withdraw_open_payment_requests(booking, user):
    """
    A cancelled booking takes no more payments: each PENDING payment link is checked with PayMongo first (one
    paid a moment ago is kept as paid), then cancelled and its checkout expired. Returns the withdrawn requests.
    The customer isn't told per link: the cancellation notice covers them.
    """
    tracker = getattr(booking, 'tracker', None)
    if not tracker:
        return []
    withdrawn = []
    for req in list(tracker.payment_requests.filter(status='PENDING')):
        req = paymongo.sync_project_request_payment(req)
        if req.status != 'PENDING':
            continue
        req.status = 'CANCELLED'
        req.save(update_fields=['status'])
        if req.paymongo_checkout_id:
            paymongo.expire_checkout_session(req.paymongo_checkout_id)
        ProjectHistoryLog.objects.create(
            project=tracker, status_reached=tracker.status, trigger_user=user,
            remarks=f'Payment request cancelled with the booking: ₱{req.amount:,.2f} — {req.label}',
        )
        withdrawn.append(req)
    return withdrawn


def _draft_portfolio(booking, user):
    """Draft the Project Hub entry on sign-off; never let a portfolio problem block the sign-off."""
    try:
        create_portfolio_draft(booking, user)
    except Exception:
        logger.exception("Could not draft portfolio entry for booking #%s", booking.pk)


def bind_proof_to_milestone(booking_id: int, phase: str, photo_url: str) -> None:
    """Attach a proof photo URL to the matching ProjectMilestone record."""
    ProjectMilestone.objects.filter(booking_id=booking_id, phase=phase).update(proof_photo_url=photo_url)

# ───────────────────────────────────────────────────────────────
from django.http import HttpResponse

from rest_framework import viewsets, status, generics
from rest_framework.decorators import action, api_view, permission_classes, throttle_classes
from rest_framework.permissions import AllowAny, IsAuthenticated, IsAdminUser, BasePermission
from rest_framework.response import Response
from rest_framework.parsers import MultiPartParser

class IsOfficeAdmin(BasePermission):
    """
    Grants access to superusers and staff members whose role resolves to OFFICE_ADMIN.

    Transition-phase strategy
    ─────────────────────────
    • Accepts 'OFFICE_ADMIN'  — current canonical enum value
    • Accepts 'Staff'         — legacy string used before the role enum migration
    • Falls back to is_staff  — catches manually-created admin accounts that have no
                                StaffProfile row yet (never locked out silently)
    • Explicitly denies 'FIELD_CREW' even when is_staff is True
    """
    def has_permission(self, request, view):
        user = request.user
        if not user or not user.is_authenticated:
            return False
        if user.is_superuser:
            return True
        # Customers can never have a StaffProfile — early exit
        if not user.is_staff:
            return False

        # Resolve the raw role string from StaffProfile (may be absent on legacy accounts)
        resolved_role = None
        try:
            resolved_role = user.staff_profile.role
        except Exception:
            pass

        # FIELD_CREW is staff but must never be able to assign crew
        if resolved_role == 'FIELD_CREW':
            return False

        # Accept current canonical value, legacy value, or any un-profiled staff account
        return resolved_role in ('OFFICE_ADMIN', 'Staff') or user.is_staff

from django.contrib.auth.models import User
from django.db import transaction
from django.db.models import Avg, Count, F, Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework_simplejwt.views import TokenObtainPairView

from .portfolio import create_portfolio_draft, sanitize_image
from .file_checks import image_from_data_url, image_problem
from . import activity, addresses, billing, cart, cash, crew_schedule, design_lock, duration, design_preview, design_review, field_work, inventory, job_materials, notifications, offline, paymongo, project_board, work_queues
from .emails import send_payment_request_email

from .models import (
    InventoryItem, GardenDesign, BlackoutDate, ServiceBooking,
    Order, OrderItem, Attendance, ProjectMilestone, StaffAttendance,
    StaffProfile, Notification, ServiceReview, ProductReview,
    ProjectTracker, ProjectHistoryLog, ProjectProgressMedia, PricingSettings,
    ProjectPayment, ProjectPaymentRequest, JobDecline,
)
from .serializers import (
    InventoryItemSerializer,
    GardenDesignSerializer,
    GardenDesignListSerializer,
    UserSerializer,
    RegisterSerializer,
    CustomTokenObtainPairSerializer,
    BlackoutDateSerializer, PublicBlackoutDateSerializer,
    ServiceBookingSerializer,
    OrderSerializer,
    ManageUserSerializer,
    AttendanceSerializer,
    ProjectMilestoneSerializer,
    StaffAttendanceSerializer,
    StockMovementSerializer,
    NotificationSerializer,
    ServiceReviewSerializer,
    ProductReviewSerializer,
    ProjectTrackerSerializer,
    ProjectTrackerListSerializer,
    ProjectHistoryLogSerializer,
    ProjectProgressMediaSerializer,
)

class CustomTokenObtainPairView(TokenObtainPairView):
    serializer_class = CustomTokenObtainPairSerializer
    # Slows password guessing: LOGINS_PER_MINUTE attempts per IP (settings: 'login')
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'login'

class RegisterView(generics.CreateAPIView):
    queryset = User.objects.all()
    permission_classes = (AllowAny,)
    serializer_class = RegisterSerializer
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'register'


class InventoryItemViewSet(viewsets.ModelViewSet):
    """
    GET /api/inventory/          → list (filterable by ?category=plant)
    GET /api/inventory/:id/      → detail
    POST, PUT, PATCH, DELETE     → admin/staff only
    """
    queryset = InventoryItem.objects.all()
    serializer_class = InventoryItemSerializer

    def get_permissions(self):
        if self.action in ['list', 'retrieve']:
            self.permission_classes = [AllowAny]
        else:
            self.permission_classes = [IsOfficeAdmin]
        return super().get_permissions()

    def get_queryset(self):
        public_reviews = Q(reviews__is_public=True)
        qs = super().get_queryset().annotate(
            avg_rating=Avg('reviews__rating', filter=public_reviews),
            review_count=Count('reviews', filter=public_reviews),
        )
        category = self.request.query_params.get('category')
        if category:
            qs = qs.filter(category=category)
        # Archived items are only listed for the office (?archived=1 on the Inventory page)
        if self.action == 'list' and not (self.request.query_params.get('archived') == '1'
                                          and IsOfficeAdmin().has_permission(self.request, self)):
            qs = qs.filter(is_active=True)
        return qs

    def perform_create(self, serializer):
        item = serializer.save()
        if item.stock_quantity:
            inventory.record(item, item.stock_quantity, 'opening', user=self.request.user, note='New item')
        activity.record(self.request.user, 'stock', 'item_added',
                        f'Added {item.name} at ₱{item.unit_price:,.2f} ({item.stock_quantity} in stock)',
                        link='/inventory', item=item.id)

    def perform_update(self, serializer):
        old_price, old_name = serializer.instance.unit_price, serializer.instance.name
        item = serializer.save()
        if item.unit_price != old_price:
            activity.record(self.request.user, 'stock', 'price_changed',
                            f'Changed the price of {item.name}: ₱{old_price:,.2f} → ₱{item.unit_price:,.2f}',
                            link='/inventory', item=item.id, old=str(old_price), new=str(item.unit_price))
        if item.name != old_name:
            activity.record(self.request.user, 'stock', 'item_renamed', f'Renamed {old_name} to {item.name}',
                            link='/inventory', item=item.id)

    @staticmethod
    def _reason(request):
        """The office's optional "why" from the confirm dialog (?reason= or body), kept with the log entry."""
        raw = request.data.get('reason') or request.query_params.get('reason')
        return ' '.join(str(raw or '').split())[:200]

    def destroy(self, request, *args, **kwargs):
        """Archive, never delete: past orders, saved designs and estimates still point at the item."""
        item = self.get_object()
        reason = self._reason(request)
        item.is_active = False
        item.save(update_fields=['is_active'])
        activity.record(request.user, 'stock', 'item_archived',
                        f'Took {item.name} off sale (archived)' + (f' — reason: {reason}' if reason else ''),
                        link='/inventory', item=item.id, reason=reason)
        return Response(self.get_serializer(item).data)

    @action(detail=True, methods=['post'])
    def restore(self, request, pk=None):
        item = self.get_object()
        item.is_active = True
        item.save(update_fields=['is_active'])
        activity.record(request.user, 'stock', 'item_restored', f'Put {item.name} back on sale',
                        link='/inventory', item=item.id)
        return Response(self.get_serializer(item).data)

    @action(detail=True, methods=['get'])
    def usage(self, request, pk=None):
        """
        GET /api/inventory/:id/usage/ — where the item is still used, for the office's confirm dialogs:
          orders {total, open}   orders with it (open = not delivered or cancelled: they still get delivered)
          reviews                product reviews of it
          designs                saved designs (and reviewed design versions) that include it
          stock {quantity, value}, stock_moves (its recorded stock history)
          in_use                 any orders, reviews or designs: a permanent delete would break those records
        Carts don't count: each request checks its items against the catalog and drops unknown ones.
        """
        return Response(inventory.usage_of(self.get_object()))

    @action(detail=False, methods=['get'])
    def archived_info(self, request):
        """GET /api/inventory/archived_info/ → {item id: {at, by, reason}}: when each archived item was archived."""
        from .models import ActivityLog
        archived = set(InventoryItem.objects.filter(is_active=False).values_list('id', flat=True))
        out = {}
        for log in ActivityLog.objects.filter(action='item_archived').select_related('actor').order_by('-created_at', '-id'):
            item_id = (log.details or {}).get('item')
            if item_id in archived and str(item_id) not in out:
                out[str(item_id)] = {'at': log.created_at, 'by': activity.name_of(log.actor) if log.actor_id else 'System',
                                     'reason': (log.details or {}).get('reason') or ''}
        return Response(out)

    @action(detail=True, methods=['post'])
    def delete_permanently(self, request, pk=None):
        """
        POST /api/inventory/:id/delete_permanently/  {confirm_name}
        The owner removes an item for good: only an archived item, only one that nothing uses (no orders, reviews or
        designs: those must keep its name and picture), and only with its exact name typed. Its stock history goes
        with it; saved carts drop it; its picture file is removed once the delete is saved. The Activity Log keeps
        what it was (name, category, price, stock).
        """
        if not request.user.is_superuser:
            return Response({'error': 'Only the System Administrator can delete items for good.'},
                            status=status.HTTP_403_FORBIDDEN)
        with transaction.atomic():
            item = InventoryItem.objects.select_for_update().get(pk=self.get_object().pk)
            if item.is_active:
                return Response({'error': 'Archive the item first. Only archived items can be deleted for good.'},
                                status=status.HTTP_400_BAD_REQUEST)
            used = inventory.usage_of(item)
            if used['in_use']:
                return Response({'error': 'This item is still used, so it stays archived.', 'usage': used},
                                status=status.HTTP_409_CONFLICT)
            if ' '.join(str(request.data.get('confirm_name') or '').split()) != ' '.join(item.name.split()):
                return Response({'error': 'Type the item’s name exactly to delete it.'}, status=status.HTTP_400_BAD_REQUEST)
            snapshot = {'item': item.id, 'name': item.name, 'category': item.category, 'unit_price': str(item.unit_price),
                        'stock_quantity': item.stock_quantity, 'stock_moves': used['stock_moves'], 'model_file': item.model_file}
            picture = item.thumbnail.name if item.thumbnail else ''
            inventory.drop_from_saved_carts(item.id)
            item.delete()
            activity.record(request.user, 'stock', 'item_deleted',
                            f'Deleted {snapshot["name"]} for good (₱{item.unit_price:,.2f}, {snapshot["stock_quantity"]} in stock, '
                            f'{snapshot["stock_moves"]} stock records)', link='/inventory', **snapshot)
            if picture:
                storage = InventoryItem._meta.get_field('thumbnail').storage
                transaction.on_commit(lambda: storage.delete(picture))
        return Response({'deleted': snapshot['item'], 'name': snapshot['name']})

    @action(detail=True, methods=['post'])
    def adjust_stock(self, request, pk=None):
        """POST {reason: restock|damaged|count, quantity, note} → the movement and the item."""
        try:
            movement = inventory.adjust(pk, request.data.get('reason'), request.data.get('quantity'),
                                        request.user, request.data.get('note', ''))
        except inventory.StockError as e:
            return Response({'error': str(e)}, status=status.HTTP_400_BAD_REQUEST)
        except InventoryItem.DoesNotExist:
            return Response({'error': 'Item not found.'}, status=status.HTTP_404_NOT_FOUND)
        verb = {'restock': 'Restocked', 'damaged': 'Wrote off', 'count': 'Corrected the count of'}.get(movement.reason, 'Adjusted')
        activity.record(request.user, 'stock', 'stock_adjusted',
                        f'{verb} {movement.item.name}: {movement.change:+d} (now {movement.quantity_after})'
                        + (f' — {movement.note}' if movement.note else ''),
                        link='/inventory', item=movement.item_id, reason=movement.reason, change=movement.change)
        return Response({'movement': StockMovementSerializer(movement).data,
                         'item': self.get_serializer(movement.item).data})

    @action(detail=True, methods=['get'])
    def stock_history(self, request, pk=None):
        item = self.get_object()
        return Response(StockMovementSerializer(item.stock_movements.select_related('user')[:50], many=True).data)


class GardenDesignViewSet(viewsets.ModelViewSet):
    """
    GET    /api/designs/        → list saved designs
    POST   /api/designs/        → create new design
    GET    /api/designs/:id/    → load specific design
    PUT    /api/designs/:id/    → save/update design
    DELETE /api/designs/:id/    → delete design
    """
    queryset = GardenDesign.objects.all()
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        user = self.request.user
        if work_queues.is_field_crew(user):
            # Crew open the design of a job they are on (and any of their own), nobody else's
            qs = GardenDesign.objects.filter(Q(bookings__assigned_crew=user) | Q(user=user)).distinct()
        elif user.is_staff or user.is_superuser:
            qs = GardenDesign.objects.all()
        else:
            qs = GardenDesign.objects.filter(user=user)
        return qs.annotate(is_locked=design_lock.locked_annotation())

    def get_serializer_class(self):
        if self.action == 'list':
            return GardenDesignListSerializer
        return GardenDesignSerializer

    def perform_create(self, serializer):
        user = self.request.user if self.request.user.is_authenticated else None
        serializer.save(user=user)

    # Booked designs are locked: the crew builds from them (design_lock.py)
    def update(self, request, *args, **kwargs):
        design = self.get_object()
        blocked = design_lock.write_error(request.user, design)
        if blocked:
            return Response(blocked[1], status=blocked[0])
        response = super().update(request, *args, **kwargs)
        info = design_lock.lock_info(design)
        if info:
            # Only the office gets here: keep a trail of every change to a design a booking uses
            activity.record(request.user, 'work', 'booked_design_changed',
                            f'Changed the design "{design.name}" used by booking #{info["booking"]}',
                            link=notifications.booking_office_path(info['booking']),
                            booking=info['booking'], design=design.id)
        return response

    # What the crew builds from: a change to any of these is a new version (design_review.py)
    BUILD_FIELDS = ('placed_items', 'dimensions', 'plant_breakdown', 'total_cost', 'terrain_height')

    def perform_update(self, serializer):
        design, data, extra = serializer.instance, serializer.validated_data, {}
        if 'placed_items' in data and 'plant_breakdown' not in data and data['placed_items'] != design.placed_items:
            # The Studio saves only the placed items: count the plant list again so it isn't the old version's
            extra['plant_breakdown'] = field_work.plant_breakdown_for(data['placed_items'], design.plant_breakdown)
        if any(f in data and data[f] != getattr(design, f) for f in self.BUILD_FIELDS) or extra:
            extra['revision'] = design.revision + 1
        serializer.save(**extra)

    def destroy(self, request, *args, **kwargs):
        design = self.get_object()
        blocked = design_lock.write_error(request.user, design, deleting=True)
        if blocked:
            return Response(blocked[1], status=blocked[0])
        picture = design.preview.name if design.preview else ''
        response = super().destroy(request, *args, **kwargs)
        design_preview.delete_file(picture)
        return response

    @action(detail=True, methods=['post'], parser_classes=[MultiPartParser])
    def preview(self, request, pk=None):
        """POST /api/designs/:id/preview/ (image, revision) → the design card's picture (design_preview.py)."""
        design = self.get_object()
        if not design_preview.can_set(request.user, design):
            return Response({'detail': 'Only the owner of this design can change its picture.'}, status=status.HTTP_403_FORBIDDEN)
        content, error = design_preview.clean_preview(request.FILES.get('image'))
        if error:
            return Response({'detail': error}, status=status.HTTP_400_BAD_REQUEST)
        design_preview.save_preview(design, content, request.data.get('revision'))
        return Response({'preview_url': design_preview.preview_url(design, request),
                         'preview_revision': design.preview_revision})

    @action(detail=True, methods=['post'])
    def duplicate(self, request, pk=None):
        """POST /api/designs/:id/duplicate/ → an unbooked copy of a design (how a customer keeps working on a booked one)."""
        original = self.get_object()
        copy = GardenDesign.objects.create(
            user=request.user if request.user.is_authenticated else None,
            name=f"{original.name} (Copy)"[:100],
            garden_image=original.garden_image,
            original_image_url=original.original_image_url,
            reference_image_url=original.reference_image_url,
            depth_data=original.depth_data,
            placed_items=original.placed_items,
            plant_breakdown=original.plant_breakdown,
            dimensions=original.dimensions,
            total_cost=original.total_cost,
            cost_estimate=original.cost_estimate,
            terrain_height=original.terrain_height,
            time_of_day=original.time_of_day,
        )
        return Response(GardenDesignSerializer(copy).data,
                        status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['patch'])
    def submit(self, request, pk=None):
        design = self.get_object()
        design.status = 'submitted'
        design.save()
        return Response({'status': 'design submitted'})

    @action(detail=False, methods=['get'], permission_classes=[IsAdminUser])
    def submitted_designs(self, request):
        qs = GardenDesign.objects.filter(status='submitted')
        serializer = GardenDesignListSerializer(qs, many=True)
        return Response(serializer.data)

    @action(detail=True, methods=['patch'], permission_classes=[IsAdminUser])
    def update_status(self, request, pk=None):
        design = self.get_object()
        new_status = request.data.get('status')
        if new_status in ['approved', 'rejected']:
            design.status = new_status
            design.save()
            return Response({'status': new_status})
        return Response({'error': 'Invalid status'}, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=True, methods=['patch'], url_path='items/(?P<item_id>[^/.]+)')
    def patch_item(self, request, pk=None, item_id=None):
        """
        PATCH /api/designs/:id/items/:item_id/
        Partially updates a single placed item inside the design's placed_items JSON array.
        Accepts any subset of: position, rotation, scale.
        """
        design = self.get_object()
        blocked = design_lock.write_error(request.user, design)
        if blocked:
            return Response(blocked[1], status=blocked[0])
        placed = design.placed_items or []

        # Find the item by its client-side id (stored as a number or string)
        target = None
        for item in placed:
            if str(item.get('id')) == str(item_id):
                target = item
                break

        if target is None:
            return Response({'error': f'Item {item_id} not found in design.'}, status=status.HTTP_404_NOT_FOUND)

        # Merge only the fields provided
        allowed_fields = {'position', 'rotation', 'scale', 'rotation_y'}
        for field, value in request.data.items():
            if field in allowed_fields:
                if field == 'rotation_y':
                    # Convenience: update just the Y axis of rotation
                    if 'rotation' not in target or not isinstance(target['rotation'], dict):
                        target['rotation'] = {'x': 0, 'y': 0, 'z': 0}
                    target['rotation']['y'] = float(value)
                else:
                    target[field] = value

        design.placed_items = placed
        design.revision += 1
        design.save(update_fields=['placed_items', 'revision', 'updated_at'])
        return Response({'status': 'updated', 'item': target})


class BlackoutDateViewSet(viewsets.ModelViewSet):
    queryset = BlackoutDate.objects.all()
    serializer_class = BlackoutDateSerializer
    
    def get_permissions(self):
        if self.request.method in ['GET', 'OPTIONS', 'HEAD']:
            self.permission_classes = [AllowAny]
        else:
            self.permission_classes = [IsOfficeAdmin]
        return super().get_permissions()

    def get_serializer_class(self):
        # The office's reason ("crew short", "owner away") is internal: customers' date pickers get dates only.
        if IsOfficeAdmin().has_permission(self.request, self):
            return BlackoutDateSerializer
        return PublicBlackoutDateSerializer


class ServiceBookingViewSet(viewsets.ModelViewSet):
    queryset = ServiceBooking.objects.all()
    serializer_class = ServiceBookingSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        user = self.request.user
        base = ServiceBooking.objects.select_related('design', 'design__garden_image', 'tracker').prefetch_related('assigned_crew', 'tracker__payment_requests', 'design_reviews__by')

        if not (user.is_staff or user.is_superuser):
            return base.filter(user=user)

        # Use getattr to avoid StaffProfile.DoesNotExist silently falling through to base.all()
        role = getattr(getattr(user, 'staff_profile', None), 'role', None)

        if role == 'FIELD_CREW':
            # M2M filter — .distinct() prevents duplicate rows from the join
            return base.filter(assigned_crew=user).distinct()

        # OFFICE_ADMIN / SUPER_ADMIN / legacy staff accounts
        return base.all()

    def list(self, request, *args, **kwargs):
        params = request.query_params
        qs = work_queues.filter_bookings(self.get_queryset(), params)
        grouped = work_queues.sectioned_page(qs, params, 'bookings', lambda rows: self.get_serializer(rows, many=True).data)
        if grouped is not None:   # the staff queue, under time headers
            return Response(grouped)
        if not work_queues.wants_page(params):
            return Response(self.get_serializer(qs, many=True).data)
        rows, meta = work_queues.paginate(qs, params)
        return Response({**meta, 'results': self.get_serializer(rows, many=True).data})

    @action(detail=False, methods=['get'])
    def counts(self, request):
        """Badge numbers for every staff booking queue, without downloading the bookings."""
        if not (request.user.is_staff or request.user.is_superuser):
            return Response({'error': 'Staff access required.'}, status=status.HTTP_403_FORBIDDEN)
        qs = self.get_queryset()
        return Response({**work_queues.booking_counts(qs), **work_queues.arrivals(qs, request.query_params.get('since'))})

    @action(detail=False, methods=['get'], permission_classes=[IsOfficeAdmin])
    def export(self, request):
        """CSV of the bookings matching the current queue and filters (same params as the list)."""
        header, rows = work_queues.booking_csv(work_queues.filter_bookings(self.get_queryset(), request.query_params))
        return work_queues.csv_response(header, rows, f'bookings-{datetime.date.today():%Y%m%d}.csv')

    @action(detail=False, methods=['get'], permission_classes=[IsOfficeAdmin])
    def schedule(self, request):
        """Dispatch calendar: bookings and crew for a date range (?from=&to=, at most 6 weeks)."""
        try:
            start = datetime.date.fromisoformat(request.query_params.get('from', ''))
            end = datetime.date.fromisoformat(request.query_params.get('to', ''))
        except ValueError:
            return Response({'error': 'from and to must be dates (YYYY-MM-DD).'}, status=status.HTTP_400_BAD_REQUEST)
        if end < start or (end - start).days >= work_queues.SCHEDULE_MAX_DAYS:
            return Response({'error': f'Pick a range of 1–{work_queues.SCHEDULE_MAX_DAYS} days.'},
                            status=status.HTTP_400_BAD_REQUEST)
        return Response(work_queues.booking_schedule(self.get_queryset(), start, end, crew_schedule.active_crew()))

    @action(detail=True, methods=['get'], url_path='crew-options', permission_classes=[IsOfficeAdmin])
    def crew_options(self, request, pk=None):
        """
        GET /api/bookings/:id/crew-options/  The crew picker: every active crew member's standing across the job's
        days (crew_schedule.for_booking), grouped: available · warn (other jobs, rest day) · unavailable (off, declined).
        """
        booking = self.get_object()
        start, end = crew_schedule.span(booking)
        rows = crew_schedule.for_booking(booking, crew_schedule.active_crew())
        for r in rows:
            r['group'] = ('unavailable' if r['state'] in crew_schedule.UNAVAILABLE
                          else 'warn' if r['state'] in crew_schedule.WARN else 'available')
        # "2 crew → about 4–5 days" (duration.py), so the office sees what each extra person buys
        return Response({'start': start, 'end': end, 'crew': rows, 'days_by_crew': duration.by_crew_size(booking)})

    # ── Job materials (panel revision 1, job_materials.py) ──

    def _materials_booking(self, request):
        """The booking, for its assigned crew (get_queryset only gives crew their own jobs) or the office."""
        role = getattr(getattr(request.user, 'staff_profile', None), 'role', None)
        if role != 'FIELD_CREW' and not IsOfficeAdmin().has_permission(request, self):
            return None
        return self.get_object()

    @action(detail=True, methods=['get'], permission_classes=[IsAuthenticated])
    def materials(self, request, pk=None):
        """GET /api/bookings/:id/materials/  planned · taken · returned · lost · out, per item, and the history."""
        booking = self._materials_booking(request)
        if booking is None:
            return Response({'error': 'Staff access required.'}, status=status.HTTP_403_FORBIDDEN)
        return Response(job_materials.summary(booking))

    def _materials_change(self, request, pk, fn, done):
        booking = self._materials_booking(request)
        if booking is None:
            return Response({'error': 'Only the crew on this job or the office can do this.'}, status=status.HTTP_403_FORBIDDEN)
        with transaction.atomic():
            booking = ServiceBooking.objects.select_for_update().get(pk=booking.pk)
            try:
                result = fn(booking, request.user, request.data.get('lines'), request.data.get('note'))
            except job_materials.MaterialsError as e:
                return Response({'error': str(e)}, status=status.HTTP_400_BAD_REQUEST)
        data = job_materials.summary(booking)
        if isinstance(result, dict):
            data['extra'] = result['extra']
        data['done'] = done
        return Response(data)

    @action(detail=True, methods=['post'], permission_classes=[IsAuthenticated])
    def checkout(self, request, pk=None):
        """POST /api/bookings/:id/checkout/  {lines: [{item_id, quantity}], note}  Load the truck: stock −n, all or
        nothing. Assigned crew or office, while the job is Preparing or Installing. Safe to resend (Idempotency-Key)."""
        return self._materials_change(request, pk, job_materials.checkout, 'checkout')

    @action(detail=True, methods=['post'], url_path='return', permission_classes=[IsAuthenticated])
    def return_materials(self, request, pk=None):
        """POST /api/bookings/:id/return/  {lines: [{item_id, quantity, damaged}], note}  Leftovers back (+stock) and
        units lost on site (recorded only). Never more than is still out for the job."""
        office = IsOfficeAdmin().has_permission(request, self)
        return self._materials_change(
            request, pk, lambda b, u, lines, note: job_materials.give_back(b, u, lines, note, office=office), 'return')

    @action(detail=False, methods=['get'], url_path='materials-short', permission_classes=[IsOfficeAdmin])
    def materials_short(self, request):
        """GET /api/bookings/materials-short/  Items the next 7 days' confirmed jobs need beyond today's stock."""
        return Response(job_materials.short_for_upcoming())

    @action(detail=True, methods=['post'], permission_classes=[IsAuthenticated])
    def decline(self, request, pk=None):
        """
        POST /api/bookings/:id/decline/  {reason, note}  An assigned crew member can't take this job (panel revision 3).
        They are taken off it and the office is told (by push too when the visit is today or tomorrow); a job left
        with no crew is back in "Needs crew". Not once they are clocked in to it: that's Report a problem.
        Safe to resend from the offline outbox.
        """
        user = request.user
        if getattr(getattr(user, 'staff_profile', None), 'role', None) != 'FIELD_CREW':
            return Response({'error': 'Only the crew on this job can decline it.'}, status=status.HTTP_403_FORBIDDEN)
        reason = str(request.data.get('reason') or '')
        note = ' '.join(str(request.data.get('note') or '').split())[:300]
        if reason not in dict(JobDecline.REASON_CHOICES):
            return Response({'error': 'Pick a reason.'}, status=status.HTTP_400_BAD_REQUEST)
        if reason == 'other' and not note:
            return Response({'error': 'Say why you can’t take it.'}, status=status.HTTP_400_BAD_REQUEST)
        with transaction.atomic():
            booking = ServiceBooking.objects.select_for_update().filter(pk=pk).first()
            if booking is None:
                return Response({'error': 'Not found.'}, status=status.HTTP_404_NOT_FOUND)
            error = crew_schedule.decline_error(booking, user)
            if error:
                recent = JobDecline.objects.filter(booking=booking, crew=user,
                                                   created_at__gte=timezone.now() - datetime.timedelta(days=1)).first()
                if recent and not booking.assigned_crew.filter(pk=user.pk).exists():
                    return Response({'ok': True, 'booking': booking.id, 'late': recent.late})   # sent twice
                return Response({'error': error}, status=status.HTTP_400_BAD_REQUEST)
            dec = crew_schedule.decline_job(booking, user, reason, note, delay=offline.delay_note(request))
            notifications.job_declined(dec)
        return Response({'ok': True, 'booking': booking.id, 'late': dec.late})

    def perform_create(self, serializer):
        # `design` is checked by the serializer (customers attach only their own); a bad id is a 400 now,
        # it used to quietly make the booking without its design. Booking it locks it (design_lock.py).
        booking = serializer.save(user=self.request.user)

        # Every booking gets a project tracker so billing and stages exist from day one.
        # The design estimate is the starting contract price; staff can adjust it.
        estimate = booking.design.total_cost if booking.design else 0
        tracker = ProjectTracker.objects.create(
            booking=booking, total_price=estimate, remaining_balance=estimate,
        )
        ProjectHistoryLog.objects.create(
            project=tracker, status_reached=tracker.status, trigger_user=self.request.user,
            remarks='Project created from customer booking.',
        )
        duration.refresh(booking)   # its working days and, from them, the expected finish
        notifications.booking_new(booking)

    # Customers may change their own request (date, time, address, notes), never its status or the
    # staff side. Their "cancel" keeps the booking as Cancelled (it used to be deleted outright).
    CUSTOMER_LOCKED = ('status', 'assigned_crew', 'staff_notes', 'milestones', 'progress_pct')

    @staticmethod
    def _is_crew(user):
        return not user.is_superuser and getattr(getattr(user, 'staff_profile', None), 'role', None) == 'FIELD_CREW'

    def perform_update(self, serializer):
        booking = serializer.instance
        user = self.request.user
        if self._is_crew(user):
            # The crew app changes jobs only through its own actions: stages, photos, check-in, submit for sign-off
            from rest_framework.exceptions import PermissionDenied
            raise PermissionDenied('Field crew update jobs from the crew app (stages, photos and sign-off), '
                                   'not by editing the booking.')
        old_date, old_address = booking.scheduled_date, booking.service_address
        by_customer = not (user.is_staff or user.is_superuser)
        if by_customer:
            for field in self.CUSTOMER_LOCKED:
                serializer.validated_data.pop(field, None)
            if 'design' in serializer.validated_data and serializer.validated_data['design'] != booking.design                     and booking.status != 'Pending':
                # The office has quoted and planned from this design: changing it is their call
                from rest_framework.exceptions import ValidationError as DRFValidationError
                raise DRFValidationError({'design': 'We are already preparing this job from your design; contact us to change it.'})
            if 'address' in serializer.validated_data and booking.status not in ('Pending', 'Preparing'):
                # The crew navigates to and checks in at this pin: once work has started, call the office
                from rest_framework.exceptions import ValidationError as DRFValidationError
                raise DRFValidationError({'address': 'Work has started at this address; contact us to change it.'})
        else:
            # The office moves the date or time with Reschedule, which asks why and tells the customer and crew
            data = serializer.validated_data
            if ('scheduled_date' in data and data['scheduled_date'] != booking.scheduled_date) or \
                    ('preferred_time' in data and data['preferred_time'] != booking.preferred_time):
                from rest_framework.exceptions import ValidationError as DRFValidationError
                raise DRFValidationError({'scheduled_date': 'Use Reschedule to move a booking: it asks why and tells '
                                                            'the customer and the crew.'})
        old_contact, old_notes = booking.contact_number, booking.notes
        booking = serializer.save()
        duration.refresh(booking)   # a new date or design moves the expected finish
        if booking.scheduled_date != old_date:
            notifications.booking_rescheduled(booking, old_date, by_customer=by_customer)
        if by_customer and booking.service_address != old_address:
            notifications.booking_address_changed(booking, old_address)
        if by_customer:
            # The customer's own changes belong in the booking's history too
            if booking.scheduled_date != old_date:
                activity.record(user, 'work', 'booking_rescheduled',
                                f'The customer moved booking #{booking.id} from {old_date:%b %d} to {booking.scheduled_date:%b %d}',
                                link=notifications.booking_office_path(booking.id), booking=booking.id, by_customer=True,
                                old_date=str(old_date), new_date=str(booking.scheduled_date))
            if booking.service_address != old_address:
                activity.record(user, 'work', 'booking_details_changed',
                                f'The customer changed the address of booking #{booking.id}',
                                link=notifications.booking_office_path(booking.id), booking=booking.id, by_customer=True,
                                fields=['address'])
        if not by_customer:
            # The office corrected the booking's details: say what, and tell the people the address affects
            changed = [label for label, before, after in (
                ('contact number', old_contact, booking.contact_number), ('customer notes', old_notes, booking.notes),
                ('address', old_address, booking.service_address)) if before != after]
            if booking.service_address != old_address:
                notifications.booking_address_fixed_by_office(booking, old_address)
            if changed:
                activity.record(user, 'work', 'booking_details_changed',
                                f'Updated the {", ".join(changed)} of booking #{booking.id}',
                                link=notifications.booking_office_path(booking.id), booking=booking.id, fields=changed)
        # (Status never changes here: it is read-only on this route; see update_status)

    def destroy(self, request, *args, **kwargs):
        """
        Customers: their "cancel" (Pending / Preparing only) keeps the booking as Cancelled.
        Staff: never. Deleting a booking would erase its project, payments, payment requests, history, photos,
        crew check-ins and reviews with it; the office cancels instead (update_status), which keeps all of that.
        """
        booking = self.get_object()
        user = request.user
        if self._is_crew(user):
            return Response({'error': 'Field crew can’t delete or cancel jobs. Ask the office.'},
                            status=status.HTTP_403_FORBIDDEN)
        if user.is_staff or user.is_superuser:
            return Response({'error': 'Bookings can’t be deleted: that would erase their payments, history and photos. '
                                      'Cancel the booking instead; everything is kept.'},
                            status=status.HTTP_405_METHOD_NOT_ALLOWED)
        if booking.status not in ('Pending', 'Preparing'):
            return Response({'error': f'This booking is already {booking.status.lower()}; contact us to change it.'},
                            status=status.HTTP_400_BAD_REQUEST)
        booking.status = 'Cancelled'
        booking.cancel_reason, booking.cancelled_at = 'Cancelled by the customer', timezone.now()
        booking.save(update_fields=['status', 'cancel_reason', 'cancelled_at'])
        withdraw_open_payment_requests(booking, user)   # no more payments on a cancelled booking
        notifications.booking_cancelled_by_customer(booking)
        activity.record(user, 'work', 'booking_cancelled', f'The customer cancelled booking #{booking.id}',
                        link=notifications.booking_office_path(booking.id), booking=booking.id, by_customer=True,
                        reason='Cancelled by the customer')
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=True, methods=['patch'], permission_classes=[IsAuthenticated])
    def update_status(self, request, pk=None):
        """
        Field crew  → may only submit their work for sign-off ('For Review').
        Office admin → any transition; approving 'Finished' is the sign-off and
                       also completes the project tracker.
        """
        user = request.user
        if not (user.is_staff or user.is_superuser):
            return Response({'error': 'Staff access required.'}, status=status.HTTP_403_FORBIDDEN)

        new_status = request.data.get('status')
        if new_status not in dict(ServiceBooking.STATUS_CHOICES):
            return Response({'error': 'Invalid status'}, status=status.HTTP_400_BAD_REQUEST)

        booking = self.get_object()  # field crew only ever see their assigned bookings
        is_office_admin = IsOfficeAdmin().has_permission(request, self)

        if not is_office_admin:
            if new_status != 'For Review':
                return Response(
                    {'error': 'Field crew can only submit work for sign-off. An office admin approves completion.'},
                    status=status.HTTP_403_FORBIDDEN,
                )
            if booking.status not in ('Preparing', 'Installing'):
                return Response(
                    {'error': f'Only active jobs can be submitted for sign-off (this one is {booking.status}).'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            blockers = field_work.sign_off_blockers(booking)
            if blockers:
                return Response({'error': 'Not ready for sign-off. ' + ' '.join(blockers), 'blockers': blockers},
                                status=status.HTTP_400_BAD_REQUEST)

        old_status = booking.status
        note = ' '.join(str(request.data.get('note') or '').split())[:300]
        cancel_reason = ''
        if new_status == 'Cancelled' and old_status != 'Cancelled':
            # The office says why: the customer reads it in their notice and in My bookings
            reason = str(request.data.get('reason') or '').strip()
            if reason not in CANCEL_REASONS:
                return Response({'error': 'Choose why the booking is cancelled.', 'reasons': CANCEL_REASONS},
                                status=status.HTTP_400_BAD_REQUEST)
            if reason == 'Other' and not note:
                return Response({'error': 'Write a short reason for the customer.'}, status=status.HTTP_400_BAD_REQUEST)
            cancel_reason = (note if reason == 'Other' else f'{reason}' + (f' — {note}' if note else ''))[:300]
        if old_status == 'For Review' and new_status == 'Installing' and not note:
            # Sending work back: the crew must know what still needs doing
            return Response({'error': 'Tell the crew what still needs doing.'}, status=status.HTTP_400_BAD_REQUEST)
        # A cancelled booking only comes back as a new request ("To confirm"): never straight to work or finished
        reopening = old_status == 'Cancelled' and new_status == 'Pending'
        if old_status == 'Cancelled' and new_status not in ('Cancelled', 'Pending'):
            return Response({'error': 'A cancelled booking can only be reopened (it goes back to “To confirm”).'},
                            status=status.HTTP_400_BAD_REQUEST)

        booking.status = new_status
        if cancel_reason:
            booking.cancel_reason, booking.cancelled_at = cancel_reason, timezone.now()
        was_reason = booking.cancel_reason
        if reopening:
            booking.cancel_reason, booking.cancelled_at = '', None
        booking.save()
        withdrawn = withdraw_open_payment_requests(booking, user) if cancel_reason else []
        # Confirming the booking asks for the downpayment (billing.py): computed, never typed by the office
        downpayment = (ask_downpayment(booking, user)
                       if is_office_admin and old_status == 'Pending' and new_status == 'Preparing' else None)
        if reopening:
            # The crew were told they no longer need to go: they're unassigned; the office assigns again after confirming
            booking.assigned_crew.clear()
            notifications.booking_reopened(booking, note)
            activity.record(user, 'work', 'booking_reopened',
                            f'Reopened booking #{booking.id} ({booking.service_type})' + (f' — {note}' if note else '')
                            + (f' (it was cancelled: {was_reason})' if was_reason else ''),
                            link=notifications.booking_office_path(booking.id), booking=booking.id, note=note,
                            was_reason=was_reason)

        materials_warning = []
        if new_status == 'For Review':
            notifications.job_review(booking, user)
            # A reminder, not a lock: more went out than the design used, and none of it came back or was lost
            materials_warning = job_materials.unaccounted(job_materials.summary(booking)['rows'])
            if materials_warning:
                notifications.materials_unaccounted(booking, user, materials_warning)
        elif old_status != new_status:
            notifications.booking_status_changed(booking, old_status, new_status, user, cancel_reason or note)
        if new_status == 'Finished':
            _complete_tracker(booking, request.user, 'Signed off by office admin.')
            _draft_portfolio(booking, request.user)
        if old_status != new_status and new_status in ('Finished', 'Cancelled'):
            done = new_status == 'Finished'
            summary = f'{"Signed off" if done else "Cancelled"} booking #{booking.id} ({booking.service_type})'
            if cancel_reason:
                summary += f' — reason: {cancel_reason}'
            if withdrawn:
                summary += f' ({len(withdrawn)} open payment link{"s" if len(withdrawn) != 1 else ""} cancelled)'
            activity.record(user, 'work', 'job_signed_off' if done else 'booking_cancelled', summary,
                            link=notifications.booking_office_path(booking.id), booking=booking.id, was=old_status,
                            reason=cancel_reason)
        if old_status == 'For Review' and new_status == 'Installing':
            activity.record(user, 'work', 'job_sent_back', f'Sent booking #{booking.id} back to the crew — {note}',
                            link=notifications.booking_office_path(booking.id), booking=booking.id, note=note)
        # Every other move is recorded too, so the booking's history says who did what (bookings/:id/history/)
        elif old_status != new_status and new_status not in ('Finished', 'Cancelled') and not reopening:
            action, text = {
                ('Pending', 'Preparing'): ('booking_confirmed', f'Confirmed booking #{booking.id} for {booking.scheduled_date:%b %d}'),
            }.get((old_status, new_status), (
                ('job_submitted', f'Submitted booking #{booking.id} for sign-off') if new_status == 'For Review'
                else ('booking_status_changed', f'Moved booking #{booking.id} from {old_status} to {new_status}')))
            activity.record(user, 'work', action, text, link=notifications.booking_office_path(booking.id),
                            booking=booking.id, was=old_status, now=new_status)

        return Response({'status': new_status, 'cancel_reason': booking.cancel_reason,
                         'withdrawn_requests': len(withdrawn), 'materials_warning': materials_warning,
                         'downpayment_request': payment_request_data(downpayment) if downpayment else None})

    RESCHEDULE_OPEN = ('Pending', 'Preparing', 'Installing')

    @staticmethod
    def _time_words(value):
        """'anytime' → 'any time'; older bookings keep their own text ("8:00 AM - 10:00 AM")."""
        return {'anytime': 'any time', 'morning': 'morning', 'afternoon': 'afternoon', '': 'any time'}.get(value or '', value)
    TIME_CHOICES = ('anytime', 'morning', 'afternoon')

    @action(detail=True, methods=['post'], permission_classes=[IsOfficeAdmin])
    def reschedule(self, request, pk=None):
        """
        POST /api/bookings/:id/reschedule/  {scheduled_date: YYYY-MM-DD, preferred_time?, reason}
        The office moves a booking: open bookings only, today or later, never onto a day blocked in Availability,
        and always with a reason (the customer and the crew are told it). Returns the booking plus `crew_busy`:
        assigned crew who already have other jobs that day (a warning, not a block).
        """
        booking = self.get_object()
        if booking.status not in self.RESCHEDULE_OPEN:
            why = {'For Review': 'the crew have finished the work'}.get(booking.status, f'it is {booking.status.lower()}')
            return Response({'error': f'This booking can’t be moved: {why}.'}, status=status.HTTP_400_BAD_REQUEST)
        try:
            new_date = datetime.date.fromisoformat(str(request.data.get('scheduled_date') or ''))
        except ValueError:
            return Response({'scheduled_date': 'Pick a date.'}, status=status.HTTP_400_BAD_REQUEST)
        if new_date < timezone.localdate():
            return Response({'scheduled_date': 'Pick today or a later date.'}, status=status.HTTP_400_BAD_REQUEST)
        if BlackoutDate.objects.filter(date=new_date).exists():
            return Response({'scheduled_date': 'That day is blocked in Availability. Pick another day, or unblock it first.'},
                            status=status.HTTP_400_BAD_REQUEST)
        new_time = str(request.data.get('preferred_time') or booking.preferred_time or 'anytime')
        if new_time != booking.preferred_time and new_time not in self.TIME_CHOICES:
            return Response({'preferred_time': 'Pick any time, morning or afternoon.'}, status=status.HTTP_400_BAD_REQUEST)
        reason = ' '.join(str(request.data.get('reason') or '').split())[:200]
        if not reason:
            return Response({'reason': 'Say why it’s moving: the customer and the crew are told.'},
                            status=status.HTTP_400_BAD_REQUEST)
        old_date, old_time = booking.scheduled_date, booking.preferred_time
        if new_date == old_date and new_time == old_time:
            return Response({'error': 'That’s the same date and time it already has.'}, status=status.HTTP_400_BAD_REQUEST)

        booking.scheduled_date, booking.preferred_time = new_date, new_time
        booking.save(update_fields=['scheduled_date', 'preferred_time', 'updated_at'])
        duration.refresh(booking)
        notifications.booking_rescheduled(booking, old_date, by_customer=False, old_time=old_time, reason=reason)
        activity.record(request.user, 'work', 'booking_rescheduled',
                        f'Moved booking #{booking.id} from {old_date:%b %d} ({self._time_words(old_time)}) to '
                        f'{new_date:%b %d} ({self._time_words(new_time)}) — reason: {reason}',
                        link=notifications.booking_office_path(booking.id), booking=booking.id,
                        old_date=str(old_date), new_date=str(new_date), old_time=old_time, new_time=new_time, reason=reason)
        busy = []
        for member in booking.assigned_crew.all():
            others = (ServiceBooking.objects.filter(assigned_crew=member, scheduled_date=new_date)
                      .exclude(pk=booking.pk).exclude(status__in=['Finished', 'Completed', 'Cancelled']).count())
            if others:
                busy.append({'name': member.get_full_name() or member.username, 'jobs': others})
        # Assigned crew who are off on the new day(s): the office reassigns them (crew_schedule)
        off = [{'id': r['id'], 'name': r['name'], 'reason': r['reason']}
               for r in crew_schedule.for_booking(booking, booking.assigned_crew.all()) if r['state'] == 'off']
        return Response({**self.get_serializer(booking).data, 'crew_busy': busy, 'crew_unavailable': off})

    @action(detail=True, methods=['get'], permission_classes=[IsOfficeAdmin])
    def history(self, request, pk=None):
        """
        GET /api/bookings/:id/history/ — everything that happened to one booking, newest first:
          booked     when the customer booked it
          the Activity Log entries naming it: confirm, crew changes, stages, reschedules, edits, send-back,
                     sign-off, cancel (with the reason), reopen; the customer's own changes too
          the project log: office stages, payments and payment links, crew problem reports
        Money is taken from the project log only (those actions write both), so nothing shows twice.
        → {results: [{key, at, group: office|crew|customer|money, kind, text, by, reason}], total}
        """
        from .models import ActivityLog
        booking = self.get_object()
        tag = f'booking #{booking.id}'
        # The date it was booked for: before its first recorded move (the booking only keeps the current date)
        first_move = (ActivityLog.objects.filter(details__booking=booking.id, action='booking_rescheduled')
                      .order_by('created_at', 'id').values_list('details', flat=True).first())
        try:
            booked_for = datetime.date.fromisoformat((first_move or {}).get('old_date') or '')
        except ValueError:
            booked_for = booking.scheduled_date
        rows = [{
            'key': 'booked', 'at': booking.created_at, 'group': 'customer', 'kind': 'booked',
            'text': f'Booked {booking.get_service_type_display()} for {booked_for:%b %d, %Y}',
            'by': activity.name_of(booking.user) if booking.user_id else '', 'reason': '',
        }]

        def group_of(user, details=None):
            if (details or {}).get('by_customer') or (user and user.pk == booking.user_id):
                return 'customer'
            role = getattr(getattr(user, 'staff_profile', None), 'role', None)
            return 'crew' if role == 'FIELD_CREW' else 'office'

        signed_off = False
        for log in (ActivityLog.objects.filter(details__booking=booking.id).exclude(area='money')
                    .select_related('actor__staff_profile')):
            d = log.details or {}
            signed_off = signed_off or log.action == 'job_signed_off'
            reason = d.get('reason') or d.get('note') or ''
            text = log.summary.replace(tag, 'the booking')
            if reason:   # its own line in the panel, so not repeated in the sentence
                text = text.replace(f' — reason: {reason}', '').replace(f' — {reason}', '')
            rows.append({'key': f'log:{log.pk}', 'at': log.created_at, 'group': group_of(log.actor, d),
                         'kind': log.action, 'text': text, 'by': activity.name_of(log.actor) if log.actor_id else 'System',
                         'reason': '' if reason == 'Cancelled by the customer' else reason})

        tracker = getattr(booking, 'tracker', None)
        if tracker:
            for h in tracker.history_logs.select_related('trigger_user__staff_profile'):
                if h.remarks == 'Project created from customer booking.' or (signed_off and h.remarks == 'Signed off by office admin.'):
                    continue
                text = h.remarks or f'Project stage: {h.get_status_reached_display()}'
                money = '₱' in text or 'payment' in text.lower()
                rows.append({'key': f'h:{h.pk}', 'at': h.timestamp, 'group': 'money' if money else group_of(h.trigger_user),
                             'kind': 'money' if money else ('problem' if text.startswith('Problem reported') else 'project'),
                             'text': text, 'by': activity.name_of(h.trigger_user) if h.trigger_user_id else 'System',
                             'reason': ''})
        rows.sort(key=lambda r: (r['at'], r['key']), reverse=True)
        return Response({'results': rows[:300], 'total': len(rows)})

    @action(detail=True, methods=['get'], permission_classes=[IsOfficeAdmin])
    def checklist(self, request, pk=None):
        """
        GET /api/bookings/:id/checklist/ — what the office's confirm / cancel / sign-off dialogs show:
          crew_names      who is assigned
          money           {total, paid, remaining, open_requests: [{label, amount}]}
          photos          {BEFORE, DURING, AFTER} counts
          stages          {done: [labels], missing: [labels]}  (the crew's stages)
          problems        what the crew reported on this job, newest first: [{at, text}]
          blockers        why the crew couldn't submit it yet (empty = ready)
          cancel_reasons  the choices for a cancellation
        """
        booking = self.get_object()
        tracker = getattr(booking, 'tracker', None)
        money = {'total': 0.0, 'paid': 0.0, 'remaining': 0.0, 'open_requests': []}
        problems = []
        photos = {'BEFORE': 0, 'DURING': 0, 'AFTER': 0}
        if tracker:
            money = {
                'total': float(tracker.total_price), 'remaining': float(tracker.remaining_balance),
                'paid': float(tracker.total_price - tracker.remaining_balance),
                'open_requests': [{'label': r.label, 'amount': float(r.amount)}
                                  for r in tracker.payment_requests.filter(status='PENDING').order_by('created_at')],
            }
            for row in ProjectProgressMedia.objects.filter(project=tracker).values('construction_phase').annotate(n=Count('id')):
                photos[row['construction_phase']] = row['n']
            marker = 'Problem reported by the crew: '
            problems = [{'at': log.timestamp, 'text': log.remarks[len(marker):]}
                        for log in ProjectHistoryLog.objects.filter(project=tracker, remarks__startswith=marker).order_by('-timestamp')[:5]]
        done = set(ProjectMilestone.objects.filter(booking=booking, phase__in=field_work.CREW_STAGES, completion_pct=100)
                   .values_list('phase', flat=True))
        labels = field_work.STAGE_LABELS
        return Response({
            'id': booking.id, 'status': booking.status,
            'crew_names': [u.get_full_name() or u.username for u in booking.assigned_crew.all()],
            'money': money, 'photos': photos, 'problems': problems,
            'stages': {'done': [labels.get(p, p) for p in field_work.CREW_STAGES if p in done],
                       'missing': [labels.get(p, p) for p in field_work.CREW_STAGES if p not in done]},
            'blockers': field_work.sign_off_blockers(booking),
            'cancel_reasons': CANCEL_REASONS,
        })

    @action(detail=True, methods=['get', 'post'], url_path='progress-media')
    def progress_media(self, request, pk=None):
        """
        GET  /api/bookings/<id>/progress-media/   before/during/after photos (crew, office, the customer)
        POST /api/bookings/<id>/progress-media/   multipart: file, construction_phase, description  [staff]
        Images are re-encoded to strip EXIF/GPS metadata before they are stored.
        """
        booking = self.get_object()  # crew: assigned only · customers: own only

        if request.method == 'GET':
            media = ProjectProgressMedia.objects.filter(project__booking=booking).select_related('uploader')
            return Response(ProjectProgressMediaSerializer(media, many=True, context={'request': request}).data)

        user = request.user
        if not (user.is_staff or user.is_superuser):
            return Response({'error': 'Only staff can upload progress photos.'}, status=status.HTTP_403_FORBIDDEN)
        if booking.status in ('Finished', 'Cancelled') and not IsOfficeAdmin().has_permission(request, self):
            return Response({'error': f'Booking #{booking.id} is {booking.status}; photos can no longer be added.'},
                            status=status.HTTP_400_BAD_REQUEST)

        phase = (request.data.get('construction_phase') or '').strip().upper()
        if phase not in dict(ProjectProgressMedia.PHASE_CHOICES):
            return Response({'error': "construction_phase must be BEFORE, DURING or AFTER."}, status=status.HTTP_400_BAD_REQUEST)
        upload = request.FILES.get('file')
        if not upload:
            return Response({'error': 'A photo is required (field name: file).'}, status=status.HTTP_400_BAD_REQUEST)
        clean, error = sanitize_image(upload)
        if error:
            return Response({'error': error}, status=status.HTTP_400_BAD_REQUEST)

        estimate = booking.design.total_cost if booking.design else 0
        tracker, _ = ProjectTracker.objects.get_or_create(
            booking=booking, defaults={'total_price': estimate, 'remaining_balance': estimate},
        )
        media = ProjectProgressMedia(
            project=tracker, construction_phase=phase, uploader=user,
            description=(request.data.get('description') or '').strip()[:500],
        )
        media.file_path.save(f'booking_{booking.id}_{phase.lower()}.jpg', clean, save=False)
        media.save()
        return Response(ProjectProgressMediaSerializer(media, context={'request': request}).data,
                        status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['delete'], url_path=r'progress-media/(?P<media_id>\d+)')
    def delete_progress_media(self, request, pk=None, media_id=None):
        booking = self.get_object()
        media = get_object_or_404(ProjectProgressMedia, pk=media_id, project__booking=booking)
        if not (media.uploader_id == request.user.id or IsOfficeAdmin().has_permission(request, self)):
            return Response({'error': 'You can only delete photos you uploaded.'}, status=status.HTTP_403_FORBIDDEN)
        if hasattr(media, 'portfolio_copy'):
            return Response({'error': 'This photo is used in the project portfolio. Remove it there first.'},
                            status=status.HTTP_400_BAD_REQUEST)
        media.file_path.delete(save=False)
        media.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=True, methods=['patch'], permission_classes=[IsAdminUser])
    def update_milestones(self, request, pk=None):
        booking = self.get_object()
        milestones   = request.data.get('milestones')
        progress_pct = request.data.get('progress_pct')
        staff_notes  = request.data.get('staff_notes')

        if milestones is not None:
            booking.milestones = milestones
        if progress_pct is not None:
            try:
                booking.progress_pct = max(0, min(100, int(progress_pct)))
            except (ValueError, TypeError):
                return Response({'error': 'progress_pct must be an integer 0-100'},
                                status=status.HTTP_400_BAD_REQUEST)
        if staff_notes is not None:
            booking.staff_notes = staff_notes

        booking.save()
        serializer = ServiceBookingSerializer(booking, context={'request': request})
        return Response(serializer.data)

    @action(detail=True, methods=['post'], url_path='design-review', permission_classes=[IsAuthenticated])
    def design_review(self, request, pk=None):
        """
        Agree the final design (design_review.py). POST {step, note?, revision?}:
          office:   send | approved_in_person
          customer: approve (revision = the version on their screen) | changes
        """
        booking = self.get_object()
        user, step = request.user, request.data.get('step')
        office = design_lock.is_office(user)
        owner = booking.user_id == user.id
        note = request.data.get('note', '')
        try:
            if step == 'send' and office:
                design_review.send(booking, user, note)
            elif step == 'approved_in_person' and office:
                design_review.approve_in_person(booking, user, note)
            elif step == 'approve' and owner:
                design_review.approve(booking, user, request.data.get('revision'))
            elif step == 'changes' and owner:
                design_review.request_changes(booking, user, note)
            elif step in ('send', 'approved_in_person', 'approve', 'changes'):
                who = 'the office' if step in ('send', 'approved_in_person') else 'the customer'
                return Response({'error': f'Only {who} can do this.'}, status=status.HTTP_403_FORBIDDEN)
            else:
                return Response({'error': 'Unknown step.'}, status=status.HTTP_400_BAD_REQUEST)
        except design_review.ReviewError as e:
            return Response({'error': str(e)}, status=status.HTTP_400_BAD_REQUEST)
        if office:
            label = 'Sent the final design' if step == 'send' else 'Recorded in-person approval of the design'
            activity.record(user, 'work', f'design_{step}', f'{label} for booking #{booking.id}',
                            link=notifications.booking_office_path(booking.id), booking=booking.id)
        booking = self.get_queryset().get(pk=booking.pk)   # fresh, with the new step
        return Response(ServiceBookingSerializer(booking, context={'request': request}).data)

    @action(detail=True, methods=['post'], permission_classes=[IsAuthenticated])
    def on_my_way(self, request, pk=None):
        """Crew: tell the customer we're coming, with an arrival estimate (15/30/45/60 min)."""
        from django.utils import timezone
        if not (request.user.is_staff or request.user.is_superuser):
            return Response({'error': 'Staff access required.'}, status=status.HTTP_403_FORBIDDEN)
        booking = self.get_object()   # crew: only their own jobs
        try:
            eta = int(request.data.get('eta_minutes'))
        except (TypeError, ValueError):
            eta = 0
        if eta not in field_work.ON_MY_WAY_ETAS:
            return Response({'error': 'Pick an arrival time: 15, 30, 45 or 60 minutes.'}, status=status.HTTP_400_BAD_REQUEST)
        not_now = field_work.start_job_error(booking)
        if not_now:
            return Response({'error': not_now}, status=status.HTTP_400_BAD_REQUEST)
        now = timezone.now()
        if booking.crew_on_way_at and now - booking.crew_on_way_at < datetime.timedelta(minutes=field_work.ON_MY_WAY_REPEAT_MINUTES):
            told = timezone.localtime(booking.crew_on_way_at).strftime('%I:%M %p').lstrip('0')
            return Response({'error': f'The customer was already told at {told}.'}, status=status.HTTP_400_BAD_REQUEST)
        booking.crew_on_way_at = now
        booking.save(update_fields=['crew_on_way_at'])
        notifications.crew_on_the_way(booking, request.user, eta)
        return Response({'crew_on_way_at': booking.crew_on_way_at})

    @action(detail=True, methods=['post'], permission_classes=[IsAuthenticated])
    def report_problem(self, request, pk=None):
        """Crew: something stops or delays the job. The office is notified and it's kept in the project history."""
        if not (request.user.is_staff or request.user.is_superuser):
            return Response({'error': 'Staff access required.'}, status=status.HTTP_403_FORBIDDEN)
        booking = self.get_object()
        reason = str(request.data.get('reason') or '').strip()[:120]
        note = str(request.data.get('note') or '').strip()[:500]
        if not reason:
            return Response({'error': 'Say what went wrong.'}, status=status.HTTP_400_BAD_REQUEST)
        note = (note + offline.delay_note(request)).strip()
        tracker = getattr(booking, 'tracker', None)
        if tracker:
            ProjectHistoryLog.objects.create(
                project=tracker, status_reached=tracker.status, trigger_user=request.user,
                remarks=f'Problem reported by the crew: {reason}' + (f' — {note}' if note else ''),
            )
        notifications.job_problem(booking, request.user, reason, note)
        return Response({'ok': True})

    @action(detail=True, methods=['post'], url_path='check_in_at_site', permission_classes=[IsAuthenticated])
    def check_in_at_site(self, request, pk=None):
        from django.utils import timezone
        booking = self.get_object()
        try:
            lat = float(request.data['latitude'])
            lng = float(request.data['longitude'])
        except (KeyError, TypeError, ValueError):
            return Response({'error': 'latitude and longitude are required numeric fields.'},
                            status=status.HTTP_400_BAD_REQUEST)

        # Enforce: staff must have an active Attendance clock-in session for THIS booking.
        active_att = Attendance.objects.filter(
            staff=request.user, clock_out_time__isnull=True
        ).first()
        if active_att is None:
            return Response(
                {'error': f'You are not clocked in. Clock in to Booking #{booking.id} on the Attendance page first.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if active_att.booking_id != booking.id:
            return Response(
                {'error': (
                    f'Your active attendance session is linked to Booking #{active_att.booking_id}, '
                    f'not Booking #{booking.id}. Switch your attendance session first.'
                )},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if booking.site_lat is not None and booking.site_lng is not None:
            dist_m = _haversine(lat, lng, booking.site_lat, booking.site_lng)
            if dist_m > SITE_RADIUS_M:
                return Response(
                    {'error': f'You are {dist_m:.0f} m from the site. Must be within {SITE_RADIUS_M} m to check in.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
        else:
            dist_m = None

        attendance = StaffAttendance.objects.create(
            booking=booking,
            staff=request.user,
            timestamp_checkin=timezone.now(),
            gps_lat_checkin=lat,
            gps_lng_checkin=lng,
            distance_at_checkin_m=dist_m,
        )
        if booking.status in ['Pending', 'Preparing']:
            booking.status = 'Installing'
            booking.save()
        return Response(StaffAttendanceSerializer(attendance).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['patch'], url_path='update_milestone', permission_classes=[IsAdminUser])
    def update_milestone(self, request, pk=None):
        booking = self.get_object()
        phase = request.data.get('phase')
        completion_pct = request.data.get('completion_pct')
        notes = request.data.get('notes', '')
        proof_photo_url_direct = request.data.get('proof_photo_url', '')

        valid_phases = dict(ProjectMilestone.PHASE_CHOICES)
        if phase not in valid_phases:
            return Response(
                {'error': f'Invalid phase. Choices: {list(valid_phases.keys())}'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if completion_pct is None:
            return Response({'error': 'completion_pct is required.'}, status=status.HTTP_400_BAD_REQUEST)
        try:
            pct = max(0, min(100, int(completion_pct)))
        except (ValueError, TypeError):
            return Response({'error': 'completion_pct must be an integer 0-100.'}, status=status.HTTP_400_BAD_REQUEST)

        if getattr(getattr(request.user, 'staff_profile', None), 'role', None) == 'FIELD_CREW':
            if phase in field_work.OFFICE_STAGES:
                return Response({'error': 'The office confirms the design and contract.'}, status=status.HTTP_403_FORBIDDEN)
            if phase not in field_work.CREW_STAGES:
                return Response({'error': 'That stage is not used any more.'}, status=status.HTTP_400_BAD_REQUEST)
            if not field_work.is_clocked_in_to(request.user, booking, at=offline.action_time(request)):
                return Response({'error': f'Start booking #{booking.id} (clock in) before updating its stages.'},
                                status=status.HTTP_400_BAD_REQUEST)
            if pct == 100 and not proof_photo_url_direct:
                return Response({'error': 'Take a photo to finish this stage.'}, status=status.HTTP_400_BAD_REQUEST)

        if phase == 'design_contract' and pct == 100 and booking.design_id and not design_review.is_approved(booking):
            return Response({'error': "The customer hasn't approved the final design yet. Send it to them, "
                                      'or record that they approved it in person.'}, status=status.HTTP_400_BAD_REQUEST)

        milestone, _ = ProjectMilestone.objects.get_or_create(booking=booking, phase=phase)
        was_done = milestone.completion_pct >= 100
        milestone.completion_pct = pct
        if notes:
            milestone.notes = notes

        # Accept a directly-supplied proof URL (e.g. from field crew image uploads)
        if proof_photo_url_direct:
            milestone.proof_photo_url = proof_photo_url_direct
        # Auto-bind proof photo from the most recent clock-out when phase completes
        elif pct == 100 and not milestone.proof_photo_url:
            latest_checkout = (
                Attendance.objects.filter(booking=booking, clock_out_time__isnull=False)
                .exclude(clock_out_photo_url='').exclude(clock_out_photo_url__isnull=True)
                .order_by('-clock_out_time').first()
            )
            if latest_checkout and latest_checkout.clock_out_photo_url:
                try:
                    milestone.proof_photo_url = latest_checkout.clock_out_photo_url.url
                except Exception:
                    pass

        milestone.save()

        # Progress is based on the 4 active pipeline phases only (not legacy phases)
        active_phases = ProjectMilestone.ACTIVE_PHASES
        completed_count = ProjectMilestone.objects.filter(
            booking=booking, phase__in=active_phases, completion_pct=100
        ).count()
        booking.progress_pct = int(completed_count / len(active_phases) * 100)
        
        # Auto-update status to Installing if not already there, since active work is happening
        started = booking.status in ['Pending', 'Preparing']
        if started:
            booking.status = 'Installing'
        booking.save()
        # The booking's history: who finished (or undid) which stage
        label = field_work.STAGE_LABELS.get(phase, dict(ProjectMilestone.PHASE_CHOICES).get(phase, phase))
        if (pct >= 100) != was_done:
            activity.record(request.user, 'work', 'stage_done' if pct >= 100 else 'stage_undone',
                            f'{"Finished" if pct >= 100 else "Undid"} {label} on booking #{booking.id}'
                            + (' (work started)' if started else ''),
                            link=notifications.booking_office_path(booking.id), booking=booking.id, phase=phase)

        serializer = ServiceBookingSerializer(booking, context={'request': request})
        return Response({
            'milestone': ProjectMilestoneSerializer(milestone).data,
            'progress_pct': booking.progress_pct,
            'booking': serializer.data,
        })


    @action(detail=False, methods=['get'], url_path='field_crew_members', permission_classes=[IsAdminUser])
    def field_crew_members(self, request):
        """GET /api/bookings/field_crew_members/ — list active FIELD_CREW users for assignment dropdowns."""
        crew = User.objects.filter(
            staff_profile__role='FIELD_CREW', is_active=True
        ).select_related('staff_profile').order_by('first_name', 'username')
        return Response([{
            'id': u.id,
            'username': u.username,
            'name': f"{u.first_name} {u.last_name}".strip() or u.username,
            'email': u.email,
        } for u in crew])

    @action(detail=True, methods=['post', 'patch', 'put'], url_path='assign_crew', permission_classes=[IsOfficeAdmin])
    def assign_crew(self, request, pk=None):
        """POST/PATCH/PUT /api/bookings/:id/assign_crew/
        Accepts crew_ids (array) to support multi-crew capacity planning.
        Also accepts legacy crew_id (single int) for backward compatibility.
        Sends notifications only to newly added crew members.
        """
        booking = self.get_object()

        # Resolve crew_ids — accept array or single legacy value
        crew_ids = request.data.get('crew_ids')
        if crew_ids is None:
            single = request.data.get('crew_id') or request.data.get('assigned_crew')
            crew_ids = [single] if single else []

        # Empty list → clear all crew. It goes through the same steps below, so the crew who are taken off
        # the job are told (it used to clear them silently) and the change is recorded.
        crew_ids = crew_ids or []

        # Validate each crew member
        crew_users = []
        for cid in crew_ids:
            try:
                crew_user = User.objects.select_related('staff_profile').get(pk=cid, is_active=True)
            except User.DoesNotExist:
                return Response({'error': f'User {cid} not found.'}, status=status.HTTP_404_NOT_FOUND)
            try:
                if crew_user.staff_profile.role != 'FIELD_CREW':
                    return Response(
                        {'error': f'{crew_user.username} is not a Field Crew member.'},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
            except Exception:
                return Response(
                    {'error': f'{crew_user.username} does not have a Field Crew profile.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            crew_users.append(crew_user)

        # Capture previously assigned IDs so we only notify newcomers
        previously_assigned = set(booking.assigned_crew.values_list('id', flat=True))

        # Their day (crew_schedule, panel revision 8), checked for newcomers only so editing a crew never gets stuck:
        # off or declined → refused unless the office gives a reason; other jobs or a rest day → saved with a warning
        newcomers = [u for u in crew_users if u.id not in previously_assigned]
        standing = crew_schedule.for_booking(booking, newcomers) if newcomers else []
        blocked = [r for r in standing if r['state'] in crew_schedule.UNAVAILABLE]
        override = ' '.join(str(request.data.get('override_reason') or '').split())[:200]
        if blocked and not override:
            who = '; '.join(f"{r['name']} ({r['reason']})" for r in blocked)
            return Response({'error': f'Not available: {who}. Pick someone else, or give a reason to assign anyway.',
                             'unavailable': [{k: r[k] for k in ('id', 'name', 'state', 'reason')} for r in blocked]},
                            status=status.HTTP_409_CONFLICT)
        warnings = [f"{r['name']}: {r['reason']}" for r in standing if r['state'] in crew_schedule.WARN]
        booking.assigned_crew.set(crew_users)
        duration.refresh(booking)   # more crew, fewer days (panel revision 4)
        if blocked:
            note = f"Assigned anyway: {'; '.join(r['name'] + ' (' + r['reason'] + ')' for r in blocked)}. Reason: {override}"
            activity.record(request.user, 'work', 'crew_override', f'Booking #{booking.id}: {note}',
                            link=notifications.booking_office_path(booking.id), booking=booking.id,
                            crew=[r['id'] for r in blocked], reason=override)
            tracker = ProjectTracker.objects.filter(booking=booking).first()
            if tracker:
                ProjectHistoryLog.objects.create(project=tracker, status_reached=tracker.status,
                                                 trigger_user=request.user, remarks=note)
        if newcomers:   # declined jobs that now have someone new are dealt with
            JobDecline.objects.filter(booking=booking, reassigned_at__isnull=True).update(reassigned_at=timezone.now())

        added = [u for u in crew_users if u.id not in previously_assigned]
        kept = {u.id for u in crew_users}
        removed = list(User.objects.filter(id__in=previously_assigned - kept))
        notifications.crew_changed(booking, added, removed)
        if added or removed:
            names = lambda users: ', '.join(activity.name_of(u) for u in users)   # noqa: E731
            parts = ([f'assigned {names(added)}'] if added else []) + ([f'removed {names(removed)}'] if removed else [])
            activity.record(request.user, 'work', 'crew_changed',
                            f'Crew for booking #{booking.id}: {"; ".join(parts)}',
                            link=notifications.booking_office_path(booking.id), booking=booking.id,
                            added=[u.id for u in added], removed=[u.id for u in removed])

        return Response({**ServiceBookingSerializer(booking, context={'request': request}).data, 'warnings': warnings})

    @action(detail=True, methods=['get'], url_path='generate_pdf', permission_classes=[IsAuthenticated])
    def generate_pdf(self, request, pk=None):
        """GET /api/bookings/<id>/generate_pdf/  →  Download a printable Work Order PDF."""
        booking = self.get_object()

        user = request.user
        role = getattr(getattr(user, 'staff_profile', None), 'role', None)
        if not (user.is_staff or user.is_superuser):
            if not booking.assigned_crew.filter(pk=user.pk).exists():
                return Response(
                    {'error': 'You are not assigned to this booking.'},
                    status=status.HTTP_403_FORBIDDEN,
                )

        try:
            from reportlab.lib.pagesizes import A4
            from reportlab.lib.units import cm
            from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
            from reportlab.lib import colors
            from reportlab.platypus import (
                SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle,
                HRFlowable, Image as RLImage, Flowable, PageBreak, KeepTogether,
            )
            from reportlab.lib.enums import TA_CENTER, TA_RIGHT, TA_LEFT
            from reportlab.graphics.shapes import (
                Drawing, Circle, Rect, Line, String as GrStr,
            )
            from reportlab.graphics import renderPDF as _renderPDF
            import io as _io
            import math as _math
        except ImportError:
            return Response(
                {'error': 'PDF library (reportlab) is not installed on this server.'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        # A font with the peso sign, arrows and circles (Helvetica has none of them; falls back to
        # Helvetica with plain text when no such font is installed). Same fonts as the proposal PDF.
        from .proposal import fonts as _pdf_fonts
        _FONT, _BOLD, _PESO = _pdf_fonts()
        _TTF = _FONT != 'Helvetica'

        buffer = _io.BytesIO()
        PAGE_W, PAGE_H = A4
        MARGIN = 1.8 * cm

        doc = SimpleDocTemplate(
            buffer, pagesize=A4,
            rightMargin=MARGIN, leftMargin=MARGIN,
            topMargin=MARGIN, bottomMargin=MARGIN,
        )

        # ── Colour palette ────────────────────────────────────────────
        DARK  = colors.HexColor('#0f172a')
        MID   = colors.HexColor('#475569')
        LIGHT = colors.HexColor('#94a3b8')
        RULE  = colors.HexColor('#e2e8f0')
        GREEN = colors.HexColor('#059669')
        ORANGE = colors.HexColor('#ea580c')
        BG    = colors.HexColor('#f8fafc')
        BG2   = colors.HexColor('#f0fdf4')

        H1    = ParagraphStyle('H1',    fontName=_BOLD, fontSize=20, leading=24, textColor=DARK, alignment=TA_CENTER, spaceAfter=2)
        H2    = ParagraphStyle('H2',    fontName=_BOLD, fontSize=10, textColor=DARK, spaceBefore=10, spaceAfter=5)
        SUB   = ParagraphStyle('SUB',   fontName=_FONT,      fontSize=9,  textColor=MID,  alignment=TA_CENTER, spaceAfter=4)
        LBL   = ParagraphStyle('LBL',   fontName=_BOLD, fontSize=8,  textColor=LIGHT)
        VAL   = ParagraphStyle('VAL',   fontName=_FONT,      fontSize=9,  textColor=DARK)
        SMALL = ParagraphStyle('SMALL', fontName=_FONT,      fontSize=7,  textColor=LIGHT, alignment=TA_CENTER)
        CELL  = ParagraphStyle('CELL',  fontName=_FONT,      fontSize=8,  textColor=DARK)
        CELLR = ParagraphStyle('CELLR', fontName=_FONT,      fontSize=8,  textColor=DARK,  alignment=TA_RIGHT)
        CELLC = ParagraphStyle('CELLC', fontName=_FONT,      fontSize=8,  textColor=MID,   alignment=TA_CENTER)
        HEAD  = ParagraphStyle('HEAD',  fontName=_BOLD, fontSize=8,  textColor=colors.white)
        HEADR = ParagraphStyle('HEADR', fontName=_BOLD, fontSize=8,  textColor=colors.white, alignment=TA_RIGHT)
        HEADC = ParagraphStyle('HEADC', fontName=_BOLD, fontSize=8,  textColor=colors.white, alignment=TA_CENTER)

        col_full = PAGE_W - 2 * MARGIN

        # ── Inline flowable for ReportLab vector drawings ─────────────
        class _DrawingFlowable(Flowable):
            def __init__(self, drawing):
                Flowable.__init__(self)
                self._d = drawing
                self.width  = drawing.width
                self.height = drawing.height
            def draw(self):
                _renderPDF.draw(self._d, self.canv, 0, 0)

        # ── Setting out: each item's label and tape measurements (setting_out.py) ──
        from .setting_out import setting_out as _setting_out, plan_drawing as _plan_drawing
        from .design_items import lot_items as _lot_items
        so = _setting_out(booking.design) if booking.design else None
        # Lot metres for AI and Studio items alike (the old parse drew Studio items off-centre)
        placed_raw = _lot_items(booking.design) if booking.design else []
        plant_num = {t['plant_id']: t['no'] for t in (so or {}).get('types', [])}   # = the BOM No. column
        plant_groups = bool(so and so['items'])

        story = []

        # ── Page 1: Administrative Details & Render ───────────────────
        story.append(Paragraph('WORK ORDER', H1))
        story.append(Paragraph(
            f'Booking #{booking.id}  ·  {booking.get_service_type_display()}  ·  {booking.scheduled_date}  ·  Status: {booking.status}',
            SUB,
        ))
        story.append(HRFlowable(width='100%', thickness=2, color=GREEN, spaceAfter=8))

        # Project details table in a clean 2-column layout to save vertical space
        story.append(Paragraph('PROJECT DETAILS', H2))
        customer = booking.user
        cname = f"{customer.first_name} {customer.last_name}".strip() or customer.username
        scheduled_val = f"{booking.scheduled_date}  ·  {booking.preferred_time or 'Morning'}"
        meta_data = [
            [
                Paragraph('CUSTOMER', LBL), Paragraph(cname, VAL),
                Paragraph('SCHEDULED', LBL), Paragraph(scheduled_val, VAL)
            ],
            [
                Paragraph('CONTACT', LBL), Paragraph(booking.contact_number or '—', VAL),
                Paragraph('STATUS', LBL), Paragraph(booking.status, VAL)
            ],
            [
                Paragraph('SITE ADDRESS', LBL), Paragraph(booking.service_address or '—', VAL),
                Paragraph('PROGRESS', LBL), Paragraph(f"{booking.progress_pct}%", VAL)
            ]
        ]
        meta_tbl = Table(meta_data, colWidths=[3.0*cm, col_full/2 - 3.0*cm, 3.0*cm, col_full/2 - 3.0*cm])
        meta_tbl.setStyle(TableStyle([
            ('ROWBACKGROUNDS', (0, 0), (-1, -1), [BG, colors.white]),
            ('TOPPADDING',     (0, 0), (-1, -1), 5),
            ('BOTTOMPADDING',  (0, 0), (-1, -1), 5),
            ('LEFTPADDING',    (0, 0), (-1, -1), 7),
            ('RIGHTPADDING',   (0, 0), (-1, -1), 7),
            ('GRID',           (0, 0), (-1, -1), 0.3, RULE),
            ('VALIGN',         (0, 0), (-1, -1), 'TOP'),
        ]))
        story.append(meta_tbl)

        # Assigned crew
        crew_names = []
        for u in booking.assigned_crew.all():
            full = f"{u.first_name} {u.last_name}".strip()
            crew_names.append(full or u.username)
        if crew_names:
            story.append(Paragraph('ASSIGNED CREW', H2))
            story.append(Paragraph('  ·  '.join(crew_names), VAL))
            story.append(Spacer(1, 4))

        # Is this the design the customer approved? (design_review.py) — printed so paper copies say so too
        if booking.design:
            rv = design_review.summary(booking)
            if rv['state'] == 'approved':
                how = 'in person' if rv['approved_in_person'] else f"by {rv['approved_by']}"
                line = (f"<font color='#059669'><b>Approved</b></font> {how} on {rv['approved_at']:%b %d, %Y} "
                        f"(version {rv['approved_revision']}). Build this version.")
            else:
                line = ("<font color='#ea580c'><b>NOT FINAL.</b></font> The customer has not approved this version "
                        "of the design. Check with the office before planting.")
            story.append(Paragraph('FINAL DESIGN', H2))
            story.append(Paragraph(line, VAL))
            story.append(Spacer(1, 4))

        # AI Design Photo (on Page 1 if present)
        ai_url = None
        if booking.design:
            ai_url = booking.design.original_image_url or None
        if ai_url:
            try:
                import requests as _req
                from PIL import Image as PILImage
                resp = _req.get(ai_url, timeout=8)
                if resp.status_code == 200:
                    img_buf = _io.BytesIO(resp.content)
                    pil = PILImage.open(img_buf).convert('RGB')
                    pil.thumbnail((700, 300), PILImage.LANCZOS)
                    out = _io.BytesIO()
                    pil.save(out, format='JPEG', quality=85)
                    out.seek(0)
                    story.append(Paragraph('AI DESIGN RENDER', H2))
                    story.append(RLImage(out, width=col_full, height=5.5*cm, kind='proportional'))
                    story.append(Spacer(1, 4))
            except Exception:
                pass

        # ── Page 2: Dedicated Blueprint & Field Reference ─────────────
        ref_url = None
        if booking.design:
            ref_url = booking.design.reference_image_url or None

        # Build Page 2 if blueprint design or site reference photo exists
        if plant_groups or (ref_url and ref_url != ai_url):
            story.append(PageBreak())

            if plant_groups:
                story.append(Paragraph('SETTING-OUT PLAN  (from above, to scale)', H2))
                story.append(Paragraph(
                    'Stand at the house facing the garden. For each item, measure straight out from the house '
                    'side of the lot, then across from the nearer side boundary (left or right). Labels match the '
                    'table below; the number before the dot is the item on the bill of materials.', CELL))
                story.append(Spacer(1, 4))
                story.append(_DrawingFlowable(_plan_drawing(booking.design, so, float(col_full), 12.5 * cm, _FONT, _BOLD)))
                story.append(Spacer(1, 6))

                SO_HEAD = [Paragraph('Label', HEADC), Paragraph('Plant / item', HEAD),
                           Paragraph('From house', HEADR), Paragraph('From side', HEADR)]
                so_rows = [SO_HEAD]
                for it in so['items']:
                    side = 'left' if it['side'] == 'left' else 'right'
                    name = it['name'] + ('  (outside the lot: check with the office)' if it['outside'] else '')
                    so_rows.append([
                        Paragraph(f"<b>{it['label']}</b>", CELLC),
                        Paragraph(name, CELL),
                        Paragraph(f"{it['from_house']:.2f} m", CELLR),
                        Paragraph(f"{it['from_side']:.2f} m from {side}", CELLR),
                    ])
                so_tbl = Table(so_rows, colWidths=[col_full * r for r in (0.1, 0.44, 0.2, 0.26)], repeatRows=1)
                so_tbl.setStyle(TableStyle([
                    ('BACKGROUND',     (0, 0), (-1, 0),  DARK),
                    ('ROWBACKGROUNDS', (0, 1), (-1, -1), [BG, colors.white]),
                    ('TOPPADDING',     (0, 0), (-1, -1), 3),
                    ('BOTTOMPADDING',  (0, 0), (-1, -1), 3),
                    ('GRID',           (0, 0), (-1, -1), 0.3, RULE),
                    ('VALIGN',         (0, 0), (-1, -1), 'MIDDLE'),
                ]))
                story.append(Paragraph(f"SETTING-OUT TABLE  ·  lot {so['width']:.2f} m wide × {so['length']:.2f} m deep  ·  measurements to 5 cm", H2))
                story.append(so_tbl)
                story.append(Spacer(1, 6))

            # Site Reference — "Before" Photo (Grouped with blueprint and legend on Page 2)
            if ref_url and ref_url != ai_url:
                try:
                    import requests as _req
                    from PIL import Image as PILImage, ImageEnhance as _PILEnh
                    resp = _req.get(ref_url, timeout=8)
                    if resp.status_code == 200:
                        img_buf = _io.BytesIO(resp.content)
                        pil = PILImage.open(img_buf).convert('RGB')
                        # Boost contrast and sharpness for high-contrast field print
                        pil = _PILEnh.Contrast(pil).enhance(1.25)
                        pil = _PILEnh.Sharpness(pil).enhance(1.3)
                        pil.thumbnail((700, 300), PILImage.LANCZOS)
                        out = _io.BytesIO()
                        pil.save(out, format='JPEG', quality=88)
                        out.seek(0)
                        # Heading and photo stay on one page
                        story.append(KeepTogether([
                            Paragraph('SITE REFERENCE  —  "Before" Photo  (use as visual anchor on site)', H2),
                            RLImage(out, width=col_full, height=5.5*cm, kind='proportional'),
                        ]))
                        story.append(Spacer(1, 4))
                except Exception:
                    pass

        # ── Page 3: Technical Specifications & Workflow Sign-off ─────
        bom = []
        if booking.design and booking.design.plant_breakdown:
            bom = booking.design.plant_breakdown

        if bom or booking.milestones or booking.staff_notes:
            # Force technical details and acknowledgement to a new page to remain the final workflow step
            if plant_groups or (ref_url and ref_url != ai_url):
                story.append(PageBreak())

            if bom:
                # ── Build spacing lookup ───────────────────────────────────
                spacing_map = {}   # plant_id (int) → spacing label string

                # Compute nearest-neighbour average spacing from placed_items
                nn_spacing = {}   # pid str → avg metres (always >= 0)
                if placed_raw:
                    pos_by_pid = {}
                    for item in placed_raw:
                        pid_key = str(item.get('plant_id', item.get('productId', '')))
                        if not pid_key:
                            continue
                        if 'x' in item and 'z' in item:
                            pos_by_pid.setdefault(pid_key, []).append(
                                (abs(float(item['x'])), abs(float(item['z']))))
                        elif 'position' in item:
                            pos_by_pid.setdefault(pid_key, []).append((
                                abs(float(item['position'].get('x', 0))),
                                abs(float(item['position'].get('z', 0))),
                            ))
                    for pid_key, positions in pos_by_pid.items():
                        if len(positions) < 2:
                            continue
                        dists = []
                        for i, (x1, z1) in enumerate(positions):
                            min_d = min(
                                _math.sqrt((x2-x1)**2 + (z2-z1)**2)
                                for j, (x2, z2) in enumerate(positions) if i != j
                            )
                            dists.append(min_d)
                        avg = sum(dists) / len(dists)
                        if avg > 0:
                            nn_spacing[pid_key] = avg

                # Priority: explicit spacing_cm → computed NN → derived from real_world_size
                # Sanitized: No prefix characters like '~', formatted as positive integers
                plant_ids = [int(r['plant_id']) for r in bom if r.get('plant_id')]
                if plant_ids:
                    from .models import InventoryItem as _Inv
                    for inv in _Inv.objects.filter(id__in=plant_ids).values('id', 'spacing_cm', 'real_world_size', 'category'):
                        pid_int = inv['id']
                        if inv['category'] != 'plant':
                            spacing_map[pid_int] = '—'   # seating and rocks have no planting spacing
                        elif inv['spacing_cm']:
                            cm_val = abs(int(inv['spacing_cm']))
                            spacing_map[pid_int] = f"{cm_val} cm OC"
                        elif str(pid_int) in nn_spacing:
                            cm_val = abs(round(nn_spacing[str(pid_int)] * 100))
                            if cm_val > 0:
                                spacing_map[pid_int] = f"{cm_val} cm OC"
                        elif inv['real_world_size']:
                            cm_val = abs(round(float(inv['real_world_size']) * 150))
                            if cm_val > 0:
                                spacing_map[pid_int] = f"{cm_val} cm OC"

                # ── BOM table — columns: No. | Plant / Item | Qty | Spacing | Unit | Total ──
                has_features = any(r.get('category', 'plant') != 'plant' for r in bom)
                story.append(Paragraph('BILL OF MATERIALS — PLANTS & GARDEN FEATURES' if has_features
                                       else 'PLANT BILL OF MATERIALS', H2))
                # Width proportions: No.(0.05) | Name(0.33) | Qty(0.08) | Spacing(0.18) | Unit(0.18) | Total(0.18)
                cw = [col_full * r for r in (0.05, 0.33, 0.08, 0.18, 0.18, 0.18)]
                bom_headers = [
                    Paragraph('No.', HEADC),
                    Paragraph('Plant / Item', HEAD),
                    Paragraph('Qty', HEADC),
                    Paragraph('Spacing', HEADC),
                    Paragraph(f'Unit ({_PESO.strip()})', HEADR),
                    Paragraph(f'Total ({_PESO.strip()})', HEADR),
                ]
                bom_rows = [bom_headers]

                grand = 0.0
                for r in bom:
                    pid_int    = int(r['plant_id']) if r.get('plant_id') else None
                    pid_str    = str(r.get('plant_id', ''))
                    qty        = float(r.get('quantity', 0))
                    unit_price = float(r.get('unit_price', 0))
                    line_total = qty * unit_price
                    grand     += line_total
                    spacing_lbl = spacing_map.get(pid_int, '100 cm OC') if pid_int else '—'
                    num_lbl    = str(plant_num.get(pid_str, '')) if pid_str in plant_num else '—'
                    bom_rows.append([
                        Paragraph(num_lbl, CELLC),
                        Paragraph(r.get('name', ''), CELL),
                        Paragraph(str(int(qty)) if qty == int(qty) else f'{qty:.1f}', CELLC),
                        Paragraph(spacing_lbl, CELLC),
                        Paragraph(f"{unit_price:,.2f}", CELLR),
                        Paragraph(f"{line_total:,.2f}", CELLR),
                    ])

                GT  = ParagraphStyle('GT',  fontName=_BOLD, fontSize=8,  textColor=DARK)
                GTR = ParagraphStyle('GTR', fontName=_BOLD, fontSize=10, textColor=GREEN, alignment=TA_RIGHT)
                bom_rows.append([
                    Paragraph('', CELLC),
                    Paragraph('GRAND TOTAL', GT),
                    Paragraph('', CELLC),
                    Paragraph('', CELLC),
                    Paragraph('', CELLR),
                    Paragraph(f"{_PESO}{grand:,.2f}", GTR),
                ])
                bom_tbl = Table(bom_rows, colWidths=cw)
                bom_tbl.setStyle(TableStyle([
                    ('BACKGROUND',     (0, 0),  (-1, 0),  DARK),
                    ('ROWBACKGROUNDS', (0, 1),  (-1, -2), [BG, colors.white]),
                    ('BACKGROUND',     (0, -1), (-1, -1), BG2),
                    ('LINEABOVE',      (0, -1), (-1, -1), 1.0, GREEN),
                    ('LINEBELOW',      (0, -1), (-1, -1), 1.0, GREEN),
                    ('TOPPADDING',     (0, 0),  (-1, -1), 5),
                    ('BOTTOMPADDING',  (0, 0),  (-1, -1), 5),
                    ('LEFTPADDING',    (0, 0),  (-1, -1), 6),
                    ('RIGHTPADDING',   (0, 0),  (-1, -1), 6),
                    ('GRID',           (0, 0),  (-1, -1), 0.2, RULE),
                    ('VALIGN',         (0, 0),  (-1, -1), 'MIDDLE'),
                    ('LINEAFTER',      (0, 0),  (0, -1),  0.5, RULE),
                ]))
                story.append(bom_tbl)
                story.append(Spacer(1, 6))

            # ── Project milestones ────────────────────────────────────
            if booking.milestones:
                story.append(Paragraph('PROJECT MILESTONES', H2))
                mc = [col_full * r for r in (0.55, 0.15, 0.30)]
                DONE_STYLE  = ParagraphStyle('DONE',  fontName=_BOLD, fontSize=9,
                                             textColor=GREEN, alignment=TA_CENTER)
                PEND_STYLE  = ParagraphStyle('PEND',  fontName=_FONT,      fontSize=9,
                                             textColor=LIGHT, alignment=TA_CENTER)
                m_rows = [[Paragraph(h, HEAD) for h in ['Milestone', 'Status', 'Completed At']]]
                for m in booking.milestones:
                    done = bool(m.get('completed', False))
                    m_rows.append([
                        Paragraph(m.get('label', ''), CELL),
                        Paragraph(('●  Done' if done else '○  Pending') if _TTF else ('Done' if done else 'Pending'), DONE_STYLE if done else PEND_STYLE),
                        Paragraph(str(m.get('completed_at') or '—')[:10], CELL),
                    ])
                m_tbl = Table(m_rows, colWidths=mc)
                m_tbl.setStyle(TableStyle([
                    ('BACKGROUND',     (0, 0), (-1, 0),  DARK),
                    ('ROWBACKGROUNDS', (0, 1), (-1, -1), [BG, colors.white]),
                    ('TOPPADDING',     (0, 0), (-1, -1), 6),
                    ('BOTTOMPADDING',  (0, 0), (-1, -1), 6),
                    ('LEFTPADDING',    (0, 0), (-1, -1), 8),
                    ('RIGHTPADDING',   (0, 0), (-1, -1), 8),
                    ('GRID',           (0, 0), (-1, -1), 0.2, RULE),
                    ('BOX',            (0, 0), (-1, -1), 1.5, DARK),
                    ('LINEBEFORE',     (0, 1), (0, -1),  3.0, GREEN),
                ]))
                story.append(m_tbl)
                story.append(Spacer(1, 6))

            # ── Field notes ───────────────────────────────────────────
            if booking.staff_notes:
                story.append(Paragraph('FIELD NOTES', H2))
                story.append(Paragraph(booking.staff_notes, VAL))
                story.append(Spacer(1, 6))

            # ── Client Acknowledgement — bordered box ─────────────────
            ACK_HDR = ParagraphStyle('ACKHDR', fontName=_BOLD, fontSize=9,
                                      textColor=colors.white)
            ACK_NOTE = ParagraphStyle('ACKNOTE', fontName=_FONT, fontSize=8,
                                       textColor=MID, spaceAfter=6)
            SIG_LBL  = ParagraphStyle('SIGLBL', fontName=_BOLD, fontSize=7,
                                       textColor=LIGHT, spaceAfter=2)
            SIG_NOTE = ParagraphStyle('SIGNOTE', fontName=_FONT, fontSize=6,
                                       textColor=LIGHT, alignment=TA_CENTER)

            ack_content = [
                [Paragraph('CLIENT ACKNOWLEDGEMENT', ACK_HDR), ''],
                [Paragraph(
                    'By signing below the client confirms that the work described in this Work Order '
                    'has been completed to a satisfactory standard.',
                    ACK_NOTE,
                ), ''],
                [
                    [
                        Paragraph('Client Signature:', SIG_LBL),
                        Spacer(1, 0.85 * cm),
                        HRFlowable(width='100%', thickness=0.8, color=DARK, spaceAfter=3),
                        Paragraph('Signature over Printed Name', SIG_NOTE),
                    ],
                    [
                        Paragraph('Date:', SIG_LBL),
                        Spacer(1, 0.85 * cm),
                        HRFlowable(width='100%', thickness=0.8, color=DARK, spaceAfter=3),
                        Paragraph('MM / DD / YYYY', SIG_NOTE),
                    ],
                ],
            ]

            ack_tbl = Table(
                ack_content,
                colWidths=[col_full * 0.65, col_full * 0.35],
            )
            ack_tbl.setStyle(TableStyle([
                ('BACKGROUND',    (0, 0), (-1, 0),  DARK),
                ('SPAN',          (0, 0), (-1, 0)),
                ('TOPPADDING',    (0, 0), (-1, 0),  6),
                ('BOTTOMPADDING', (0, 0), (-1, 0),  6),
                ('LEFTPADDING',   (0, 0), (-1, 0),  10),
                ('BACKGROUND',    (0, 1), (-1, 1),  BG),
                ('SPAN',          (0, 1), (-1, 1)),
                ('TOPPADDING',    (0, 1), (-1, 1),  6),
                ('BOTTOMPADDING', (0, 1), (-1, 1),  4),
                ('LEFTPADDING',   (0, 1), (-1, 1),  10),
                ('RIGHTPADDING',  (0, 1), (-1, 1),  10),
                ('VALIGN',        (0, 2), (-1, 2),  'BOTTOM'),
                ('TOPPADDING',    (0, 2), (-1, 2),  8),
                ('BOTTOMPADDING', (0, 2), (-1, 2),  10),
                ('LEFTPADDING',   (0, 2), (-1, 2),  10),
                ('RIGHTPADDING',  (0, 2), (-1, 2),  10),
                ('BOX',           (0, 0), (-1, -1), 1.5, DARK),
                ('LINEAFTER',     (0, 2), (0, 2),   0.5, RULE),
            ]))
            story.append(ack_tbl)

        # ── Footer ───────────────────────────────────────────────────
        from django.utils import timezone as _tz
        story.append(Spacer(1, 10))
        story.append(HRFlowable(width='100%', thickness=0.3, color=RULE, spaceAfter=4))
        story.append(Paragraph(
            f'Generated {_tz.localdate().strftime("%B %d, %Y")}  ·  Garden Studio  ·  '
            f'Work Order #{booking.id}  ·  CONFIDENTIAL — INTERNAL FIELD USE ONLY',
            SMALL,
        ))

        # ── Diagonal watermark on every page ─────────────────────────
        _WM_W, _WM_H = PAGE_W, PAGE_H

        def _watermark(canv, _doc):
            canv.saveState()
            canv.setFont(_BOLD, 52)
            canv.setFillColor(colors.Color(0.72, 0.72, 0.72, alpha=0.09))
            canv.translate(_WM_W / 2, _WM_H / 2)
            canv.rotate(42)
            canv.drawCentredString(0, 30, 'CONFIDENTIAL')
            canv.setFont(_FONT, 18)
            canv.setFillColor(colors.Color(0.72, 0.72, 0.72, alpha=0.07))
            canv.drawCentredString(0, -22, 'INTERNAL — FIELD USE ONLY')
            canv.restoreState()

        doc.build(story, onFirstPage=_watermark, onLaterPages=_watermark)
        buffer.seek(0)

        from django.http import HttpResponse as DjangoHttpResponse
        pdf_response = DjangoHttpResponse(buffer.getvalue(), content_type='application/pdf')
        pdf_response['Content-Disposition'] = f'attachment; filename="work-order-{booking.id}.pdf"'
        pdf_response['Access-Control-Expose-Headers'] = 'Content-Disposition'
        return pdf_response


class OrderViewSet(viewsets.ReadOnlyModelViewSet):
    serializer_class = OrderSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        qs = (Order.objects.select_related('delivery_crew', 'delivered_by')
              .prefetch_related('items__item', 'items__review').order_by('-created_at'))
        user = self.request.user
        # Field crew only see the orders they were given to deliver
        if work_queues.is_field_crew(user):
            return qs.filter(delivery_crew=user)
        # Admins and office staff can see all orders
        if user.is_staff or user.is_superuser:
            return qs
        # Standard users can only see their own orders
        return qs.filter(user=user)

    def list(self, request, *args, **kwargs):
        paymongo.expire_unpaid_online_orders()
        params = request.query_params
        qs = work_queues.filter_orders(self.get_queryset(), params)
        grouped = work_queues.sectioned_page(qs, params, 'orders', lambda rows: self.get_serializer(rows, many=True).data)
        if grouped is not None:   # the staff queue, under time headers
            return Response(grouped)
        if not work_queues.wants_page(params):
            return Response(self.get_serializer(qs, many=True).data)
        rows, meta = work_queues.paginate(qs, params)
        return Response({**meta, 'results': self.get_serializer(rows, many=True).data})

    @action(detail=False, methods=['get'])
    def counts(self, request):
        """Badge numbers for every staff order queue, without downloading the orders."""
        if not (request.user.is_staff or request.user.is_superuser):
            return Response({'error': 'Staff access required.'}, status=status.HTTP_403_FORBIDDEN)
        paymongo.expire_unpaid_online_orders()
        qs = self.get_queryset()
        return Response({**work_queues.order_counts(qs), **work_queues.arrivals(qs, request.query_params.get('since'))})

    @action(detail=False, methods=['get'], permission_classes=[IsOfficeAdmin])
    def export(self, request):
        """CSV of the orders matching the current queue and filters (same params as the list)."""
        header, rows = work_queues.order_csv(work_queues.filter_orders(self.get_queryset(), request.query_params))
        return work_queues.csv_response(header, rows, f'orders-{datetime.date.today():%Y%m%d}.csv')

    def destroy(self, request, *args, **kwargs):
        instance = self.get_object()
        is_staff = request.user.is_staff or request.user.is_superuser
        if not is_staff:
            return self._customer_cancel(request, instance)
        with transaction.atomic():
            if instance.status not in ('Cancelled', 'Delivered'):
                paymongo.release_stock(instance, 'deleted by the office', user=request.user)
            instance.delete()
        if instance.paymongo_checkout_id:
            paymongo.expire_checkout_session(instance.paymongo_checkout_id)
        return Response(status=status.HTTP_204_NO_CONTENT)

    def _customer_cancel(self, request, instance):
        """
        A customer's "Cancel order": the order is kept as Cancelled (it used to be deleted, which took it
        out of the order history, the reports and the office's view). Only an order not yet packed or paid.
        """
        refused = Response({'error': 'This order can no longer be cancelled here. Please contact us.'},
                           status=status.HTTP_400_BAD_REQUEST)
        # Locked: the PayMongo webhook may be marking this same order paid right now
        with transaction.atomic():
            order = Order.objects.select_for_update().get(pk=instance.pk)
            if order.status != 'Pending' or order.payment_status == 'Paid':
                return refused   # a paid order needs a refund from staff, not a quiet cancel
            paymongo.release_stock(order, 'cancelled by the customer', user=request.user)
            order.status = 'Cancelled'
            order.save(update_fields=['status'])
            notifications.order_withdrawn(order)   # the office may be about to pack it
        if order.paymongo_checkout_id:
            paymongo.expire_checkout_session(order.paymongo_checkout_id)
        activity.record(request.user, 'work', 'order_cancelled',
                        f'{activity.name_of(request.user)} cancelled their order #{order.id} '
                        f'(₱{order.total_price:,.2f}, {"cash on delivery" if order.payment_method == "cod" else "online, not paid"})',
                        link=notifications.order_office_path(order.id), order=order.id, by_customer=True)
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=True, methods=['patch'], permission_classes=[IsAuthenticated])
    def update_status(self, request, pk=None):
        order = self.get_object()
        new_payment_status = request.data.get('payment_status')

        if not (request.user.is_staff or request.user.is_superuser):
            return Response({'error': 'Unauthorized'}, status=status.HTTP_403_FORBIDDEN)
        if new_payment_status and new_payment_status not in dict(Order.PAYMENT_STATUS_CHOICES):
            return Response({'error': f'Invalid payment status: {new_payment_status}'}, status=status.HTTP_400_BAD_REQUEST)
        new_status = _normalize_order_status(request.data.get('status'))
        if new_status is False:
            return Response({'error': f"Invalid status: {request.data.get('status')}"}, status=status.HTTP_400_BAD_REQUEST)

        order, error = work_queues.change_order(
            order.pk, new_status, new_payment_status, IsOfficeAdmin().has_permission(request, self), actor=request.user,
            when=offline.action_time(request))
        if error:
            return Response({'error': error}, status=status.HTTP_400_BAD_REQUEST)
        return Response(OrderSerializer(order, context={'request': request}).data, status=status.HTTP_200_OK)

    @action(detail=False, methods=['post'])
    def bulk_status(self, request):
        """Move many orders at once (e.g. ship today's packed orders). Each order follows the usual rules."""
        if not (request.user.is_staff or request.user.is_superuser):
            return Response({'error': 'Staff access required.'}, status=status.HTTP_403_FORBIDDEN)
        new_status = _normalize_order_status(request.data.get('status'))
        ids = request.data.get('ids')
        if not new_status:
            return Response({'error': 'A valid status is required.'}, status=status.HTTP_400_BAD_REQUEST)
        if not isinstance(ids, list) or not ids or len(ids) > work_queues.MAX_PAGE_SIZE \
                or not all(isinstance(i, int) for i in ids):
            return Response({'error': f'Send 1–{work_queues.MAX_PAGE_SIZE} order ids.'}, status=status.HTTP_400_BAD_REQUEST)

        is_office_admin = IsOfficeAdmin().has_permission(request, self)
        # Optional: who delivers this batch (e.g. "ship these 5 with Eddie")
        crew = None
        if request.data.get('delivery_crew'):
            if not is_office_admin:
                return Response({'error': 'Only the office assigns deliveries.'}, status=status.HTTP_403_FORBIDDEN)
            crew = User.objects.filter(pk=request.data['delivery_crew']).first()
            if crew is None:
                return Response({'error': 'That crew member was not found.'}, status=status.HTTP_400_BAD_REQUEST)

        visible = set(self.get_queryset().filter(pk__in=ids).values_list('pk', flat=True))  # crew: only their own
        updated, failed = [], []
        for pk in dict.fromkeys(ids):
            if pk not in visible:
                failed.append({'id': pk, 'error': f'Order #{pk} was not found.'})
                continue
            order, error = work_queues.change_order(pk, new_status, None, is_office_admin, actor=request.user)
            if not error and crew is not None:
                error = work_queues.assign_delivery(order, crew)
            if error:
                failed.append({'id': pk, 'error': error})
            else:
                updated.append(pk)
        return Response({'updated': updated, 'failed': failed})

    @action(detail=True, methods=['post'], permission_classes=[IsOfficeAdmin])
    def assign_delivery(self, request, pk=None):
        """Choose which crew member delivers this order ({crew_id: id} or {crew_id: null} to unassign)."""
        order = self.get_object()
        crew_id = request.data.get('crew_id')
        crew = User.objects.filter(pk=crew_id).first() if crew_id else None
        if crew_id and crew is None:
            return Response({'error': 'That crew member was not found.'}, status=status.HTTP_400_BAD_REQUEST)
        error = work_queues.assign_delivery(order, crew)
        if error:
            return Response({'error': error}, status=status.HTTP_400_BAD_REQUEST)
        return Response(OrderSerializer(order, context={'request': request}).data)

    @action(detail=False, methods=['get'])
    def my_deliveries(self, request):
        """The signed-in crew member's delivery run and the COD cash they collected today."""
        if not (request.user.is_staff or request.user.is_superuser):
            return Response({'error': 'Staff access required.'}, status=status.HTTP_403_FORBIDDEN)
        active, done, cash_total = work_queues.my_deliveries(request.user)
        holding = list(cash.with_crew(request.user))
        ctx = {'request': request}
        return Response({
            'active': OrderSerializer(active, many=True, context=ctx).data,
            'delivered_today': OrderSerializer(done, many=True, context=ctx).data,
            'cash_today': str(cash_total),
            # Not yet handed to the office (any day), so yesterday's forgotten cash still shows
            'cash_to_hand_in': str(sum((o.total_price for o in holding), 0)),
            'cash_orders': len(holding),
        })

    @action(detail=True, methods=['post'])
    def report_problem(self, request, pk=None):
        """Crew can't complete a delivery: tell the office (the order stays with the crew member)."""
        if not (request.user.is_staff or request.user.is_superuser):
            return Response({'error': 'Staff access required.'}, status=status.HTTP_403_FORBIDDEN)
        order = self.get_object()  # crew: only orders assigned to them
        reason = str(request.data.get('reason') or '').strip()[:120]
        note = str(request.data.get('note') or '').strip()[:500]
        if not reason:
            return Response({'error': 'Say what went wrong.'}, status=status.HTTP_400_BAD_REQUEST)
        notifications.delivery_problem(order, request.user, reason, (note + offline.delay_note(request)).strip())
        return Response({'ok': True})

    @action(detail=False, methods=['get'])
    def pick_list(self, request):
        """Items to gather for a batch of orders, plus one packing slip per order."""
        if not (request.user.is_staff or request.user.is_superuser):
            return Response({'error': 'Staff access required.'}, status=status.HTTP_403_FORBIDDEN)
        params = request.query_params
        qs = self.get_queryset()
        ids = [int(i) for i in params.get('ids', '').split(',') if i.strip().isdigit()]
        qs = qs.filter(pk__in=ids) if ids else work_queues.filter_orders(qs, {**params.dict(), 'queue': params.get('queue') or 'to_pack'})
        return Response(work_queues.pick_list(qs.order_by('created_at')[:work_queues.PICK_LIST_LIMIT]))


def _normalize_order_status(value):
    """None when no status was sent, False when it isn't a real status, else the canonical name."""
    if not value:
        return None
    # Accept the snake_case variants older clients send
    value = {'shipped': 'Shipped', 'out_for_delivery': 'Out for Delivery',
             'delivered': 'Delivered', 'cancelled': 'Cancelled'}.get(value, value)
    return value if value in dict(Order.STATUS_CHOICES) else False


def normalize_ph_mobile(raw):
    """'0917 123 4567', '+63 917-123-4567', '639171234567' -> '09171234567'; None if not a PH mobile."""
    digits = re.sub(r'[\s\-().]', '', str(raw or ''))
    match = re.fullmatch(r'(?:\+?63|0)?(9\d{9})', digits)
    return f'0{match.group(1)}' if match else None


@api_view(['POST'])
def checkout(request):
    data = request.data
    customer_name = data.get('customer_name')
    customer_email = data.get('customer_email')
    customer_phone = data.get('customer_phone', '')
    payment_method = data.get('payment_method', 'online')
    items_data = data.get('items', [])
    # Any client-sent total_price is ignored: the server prices the order from the catalog.
    # (Trusting it let a modified request pay ₱1 for any order.)

    if payment_method not in dict(Order.PAYMENT_METHOD_CHOICES):
        return Response({'error': 'Invalid payment method.'}, status=status.HTTP_400_BAD_REQUEST)
    if not isinstance(items_data, list) or not items_data:
        return Response({'error': 'Your cart is empty.'}, status=status.HTTP_400_BAD_REQUEST)
    quantities = {}
    for item_data in items_data:
        try:
            item_id = int(item_data['id'])
            quantity = int(item_data.get('quantity', 1))
        except (KeyError, TypeError, ValueError):
            return Response({'error': 'Each item needs a numeric id and quantity.'}, status=status.HTTP_400_BAD_REQUEST)
        if not 1 <= quantity <= 999:
            return Response({'error': 'Quantities must be between 1 and 999.'}, status=status.HTTP_400_BAD_REQUEST)
        quantities[item_id] = quantities.get(item_id, 0) + quantity

    if not customer_name or not customer_email:
        return Response({'error': 'Name and email are required.'}, status=status.HTTP_400_BAD_REQUEST)
    # The delivery address: town and barangay in Quezon, street, and a map pin the rider navigates to
    try:
        delivery = addresses.address_from_request(data)
    except addresses.AddressError as e:
        return Response({'error': str(e), 'field': 'address'}, status=status.HTTP_400_BAD_REQUEST)
    # The rider calls this number on delivery
    customer_phone = normalize_ph_mobile(customer_phone)
    if not customer_phone:
        return Response({'error': 'Enter a valid PH mobile number, e.g. 09171234567.'}, status=status.HTTP_400_BAD_REQUEST)
    if payment_method == 'cod' and not request.user.is_authenticated:
        return Response({'error': 'Please log in to use Cash on Delivery, or pay online.'}, status=status.HTTP_400_BAD_REQUEST)

    # Return stock held by abandoned online payments before checking availability
    paymongo.expire_unpaid_online_orders()

    pricing = PricingSettings.current()
    shipping_fee = pricing.shipping_fee
    try:
        with transaction.atomic():
            order = Order(
                user=request.user if request.user.is_authenticated else None,
                customer_name=customer_name,
                customer_email=customer_email,
                customer_phone=customer_phone,
                payment_method=payment_method,
                receipt_token=secrets.token_urlsafe(32),
                total_price=0,
                stock_state='reserved',   # its items are held below (inventory.hold_for_order)
            )
            addresses.apply_to_order(order, delivery)
            order.save()

            subtotal = 0
            for item_id, quantity in quantities.items():
                # select_for_update() locks the row until transaction ends, preventing race conditions
                try:
                    inventory_item = InventoryItem.objects.select_for_update().get(id=item_id)
                except InventoryItem.DoesNotExist:
                    raise ValueError(f"Item with ID {item_id} does not exist.")

                if not inventory_item.is_active:
                    raise ValueError(f"{inventory_item.name} is no longer sold. Remove it from your cart.")
                if inventory_item.stock_quantity < quantity:
                    raise ValueError(f"Insufficient stock for {inventory_item.name}. Available: {inventory_item.stock_quantity}")

                # Held for this order: no longer for sale, still on the shelf until the office packs it
                inventory.hold_for_order(inventory_item, quantity, order,
                                         user=request.user if request.user.is_authenticated else None)

                OrderItem.objects.create(
                    order=order,
                    item=inventory_item,
                    quantity=quantity,
                    price_at_booking=inventory_item.unit_price
                )
                subtotal += inventory_item.unit_price * quantity

            order.total_price = subtotal + shipping_fee
            if payment_method == 'cod' and pricing.cod_max_amount and order.total_price > pricing.cod_max_amount:
                # Raising rolls back the order and the stock it took
                raise ValueError(f'Cash on Delivery is available for orders up to ₱{pricing.cod_max_amount:,.0f}. '
                                 'Please pay online with QR Ph, GCash, Maya or card.')
            order.save(update_fields=['total_price'])

        if order.payment_method == 'cod':
            notifications.order_new(order)
            notifications.order_placed(order)   # online orders are confirmed to the buyer once paid
        cart.clear_saved_cart(request.user)   # the cart became this order (on every device)
        return Response({'message': 'Order successfully placed!', 'order_id': order.id,
                         'receipt_token': order.receipt_token,
                         'subtotal': float(subtotal), 'shipping_fee': float(shipping_fee),
                         'total_price': float(order.total_price)},
                        status=status.HTTP_201_CREATED)

    except ValueError as e:
        return Response({'error': str(e)}, status=status.HTTP_400_BAD_REQUEST)
    except Exception as e:
        return Response({'error': str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


# ─────────────────────────────────────────────────────────────────────────────
# PayMongo Payment Endpoints (QR Ph / GCash / Maya / Card)
# ─────────────────────────────────────────────────────────────────────────────

def _can_view_order(request, order, token=''):
    """Owner, staff, or anyone holding the order's receipt token (guest checkouts)."""
    user = request.user
    if user.is_authenticated and (user.is_staff or user.is_superuser or order.user_id == user.id):
        return True
    return bool(token and order.receipt_token and secrets.compare_digest(token, order.receipt_token))


@api_view(['POST'])
def create_checkout_session(request):
    """
    Accept an order_id and return a PayMongo hosted checkout_url for it.
    Also used by "Pay now" on My Orders: an open session is reused instead of making a new one.
    """
    order_id = request.data.get('order_id')
    if not order_id:
        return Response({'error': 'order_id is required.'}, status=status.HTTP_400_BAD_REQUEST)

    try:
        order = Order.objects.get(id=order_id)
    except (Order.DoesNotExist, ValueError, TypeError):
        return Response({'error': 'Order not found.'}, status=status.HTTP_404_NOT_FOUND)
    # Only the customer who placed an order can pay for it (guest orders have no owner)
    if order.user_id and order.user_id != getattr(request.user, 'id', None):
        return Response({'error': 'Order not found.'}, status=status.HTTP_404_NOT_FOUND)

    order = paymongo.sync_order_payment(order)
    if order.payment_status == 'Paid' or order.status == 'Cancelled':
        return Response({'error': f'Order #{order.id} is already {order.payment_status if order.payment_status == "Paid" else "cancelled"}.'},
                        status=status.HTTP_400_BAD_REQUEST)
    if order.payment_method != 'online':
        return Response({'error': 'This order is Cash on Delivery.'}, status=status.HTTP_400_BAD_REQUEST)

    try:
        if order.paymongo_checkout_id:
            session = paymongo.retrieve_checkout_session(order.paymongo_checkout_id)
            if session['attributes'].get('status') == 'active':
                return Response({'checkout_url': session['attributes']['checkout_url']})

        receipt = f"{settings.FRONTEND_URL}/order-success?order_id={order.id}&token={order.receipt_token}"
        session_id, checkout_url = paymongo.create_checkout_session(
            order, success_url=receipt, cancel_url=f"{receipt}&cancelled=1")
    except paymongo.PayMongoError as e:
        return Response({'error': str(e)}, status=status.HTTP_502_BAD_GATEWAY)

    order.paymongo_checkout_id = session_id
    order.save(update_fields=['paymongo_checkout_id'])
    return Response({'checkout_url': checkout_url})


@api_view(['GET'])
@permission_classes([AllowAny])
def order_receipt(request, pk):
    """
    GET /api/order-receipt/<id>/?token=...
    The order-success page reads the real payment state from here, never from its URL.
    Unpaid online orders are checked against PayMongo, so this works without webhooks (localhost).
    """
    order = Order.objects.filter(pk=pk).first()
    if not order or not _can_view_order(request, order, request.query_params.get('token', '')):
        return Response({'error': 'Order not found.'}, status=status.HTTP_404_NOT_FOUND)
    order = paymongo.sync_order_payment(order)
    return Response({
        'id': order.id,
        'customer_name': order.customer_name,
        'total_price': float(order.total_price),
        'payment_method': order.payment_method,
        'payment_status': order.payment_status,
        'status': order.status,
        'created_at': order.created_at,
        'paid_at': order.paid_at,
        'items': [{'name': oi.item.name if oi.item else 'Deleted item', 'quantity': oi.quantity}
                  for oi in order.items.select_related('item')],
    })


@csrf_exempt
def paymongo_webhook(request):
    """
    PayMongo sends a signed POST here when a checkout session is paid.
    Register https://<domain>/api/paymongo-webhook/ for event checkout_session.payment.paid.
    """
    if request.method != 'POST':
        return HttpResponse(status=405)
    if not paymongo.verify_webhook_signature(request.body, request.META.get('HTTP_PAYMONGO_SIGNATURE', '')):
        return HttpResponse(status=400)
    try:
        event = json.loads(request.body)['data']['attributes']
    except (ValueError, KeyError, TypeError):
        return HttpResponse(status=400)

    if event.get('type') == 'checkout_session.payment.paid':
        session = event.get('data') or {}
        metadata = session.get('attributes', {}).get('metadata') or {}
        payment = paymongo.paid_payment(session)

        def by_session_or_metadata(model, key):
            obj_id = metadata.get(key)
            return (model.objects.filter(paymongo_checkout_id=session.get('id')).first()
                    or (model.objects.filter(pk=obj_id).first() if str(obj_id or '').isdigit() else None))

        order = by_session_or_metadata(Order, 'order_id')
        req = None if order else by_session_or_metadata(ProjectPaymentRequest, 'project_payment_request_id')
        if payment and order:
            paymongo.mark_order_paid(order, payment)
        elif payment and req:
            paymongo.mark_project_request_paid(req, payment)
        else:
            logger.warning('PayMongo webhook: no order/payment request/payment for session %s', session.get('id'))

    # Always 200 for verified events so PayMongo stops retrying
    return HttpResponse(status=200)


def payment_request_data(req):
    return {
        'id': req.id,
        'kind': req.kind,
        'label': req.label,
        'amount': float(req.amount),
        'status': req.status,
        'status_display': req.get_status_display(),
        'created_at': req.created_at,
        'paid_at': req.paid_at,
        'pay_url': f"{settings.FRONTEND_URL}/pay/{req.token}",
    }


def create_payment_request(tracker, kind, user):
    """
    Ask the customer for the downpayment or the balance: billing.py works out the amount (the office never types
    it). Makes the /pay/<token> link and tells the customer (bell + email). Returns (request, email sent, email
    message); raises billing.BillingError when there is nothing to ask for. Locked, so two clicks make one link.
    """
    ps = PricingSettings.current()
    with transaction.atomic():
        tracker = ProjectTracker.objects.select_for_update().select_related('booking__user').get(pk=tracker.pk)
        amount = billing.amount_for(tracker, kind, ps)
        label = billing.label_for(kind, ps)
        req = ProjectPaymentRequest.objects.create(project=tracker, kind=kind, label=label, amount=amount,
                                                   token=secrets.token_urlsafe(32), created_by=user)
        ProjectHistoryLog.objects.create(project=tracker, status_reached=tracker.status, trigger_user=user,
                                         remarks=f"Payment requested: ₱{amount:,.2f} — {label}")
    activity.record(user, 'money', 'payment_requested',
                    f'Asked for ₱{amount:,.2f} on booking #{tracker.booking_id} — {label}',
                    link=notifications.booking_office_path(tracker.booking_id), booking=tracker.booking_id)
    notifications.notify([tracker.booking.user], 'payment_request',
                         f"Payment request for your project: {label} ₱{amount:,.2f}. "
                         "Pay online with QR Ph, GCash, Maya or card.", link=f'/pay/{req.token}')
    sent, email_message = send_payment_request_email(req)
    return req, sent, email_message


def ask_downpayment(booking, user):
    """Confirming a booking asks for the downpayment, once. None when there is nothing to ask for
    (no contract price yet, 0% in Pricing, already paid, or a link is already open)."""
    tracker = getattr(booking, 'tracker', None)
    if tracker is None:
        return None
    try:
        return create_payment_request(tracker, billing.DOWNPAYMENT, user)[0]
    except billing.BillingError:
        return None


def withdraw_payment_request(req, user, remarks):
    """Cancel an open link (unless PayMongo says it was paid a moment ago) and expire its checkout. True if cancelled."""
    req = paymongo.sync_project_request_payment(req)
    if req.status != 'PENDING':
        return False
    req.status = 'CANCELLED'
    req.save(update_fields=['status'])
    if req.paymongo_checkout_id:
        paymongo.expire_checkout_session(req.paymongo_checkout_id)
    ProjectHistoryLog.objects.create(project=req.project, status_reached=req.project.status, trigger_user=user,
                                     remarks=remarks)
    return True


def reprice_downpayment(tracker, user):
    """
    The contract price changed: an unpaid downpayment link follows it. The new amount replaces the old one on
    the same link (any open PayMongo checkout still holds the old amount, so it is expired), and the customer is
    told. When nothing is left to pay on it, the link is withdrawn.
    """
    ps = PricingSettings.current()
    for req in list(tracker.payment_requests.filter(status='PENDING', kind=billing.DOWNPAYMENT)):
        req = paymongo.sync_project_request_payment(req)
        if req.status != 'PENDING':
            continue
        tracker.refresh_from_db(fields=['total_price', 'remaining_balance'])
        others = sum((r.amount for r in tracker.payment_requests.filter(status='PENDING').exclude(pk=req.pk)), Decimal(0))
        new = min(billing.downpayment_due(tracker, ps), max(Decimal(0), tracker.remaining_balance - others))
        if new <= 0:
            if withdraw_payment_request(req, user, f'Downpayment link withdrawn after the price change: nothing left to '
                                                   f'pay on it (it asked for ₱{req.amount:,.2f})'):
                notifications.payment_request_withdrawn(req)
            continue
        if new == req.amount:
            continue
        old = req.amount
        if req.paymongo_checkout_id:
            paymongo.expire_checkout_session(req.paymongo_checkout_id)
        req.amount, req.paymongo_checkout_id = new, ''
        req.save(update_fields=['amount', 'paymongo_checkout_id'])
        ProjectHistoryLog.objects.create(project=tracker, status_reached=tracker.status, trigger_user=user,
                                         remarks=f'Downpayment link updated with the contract price: ₱{old:,.2f} → ₱{new:,.2f}')
        notifications.notify([tracker.booking.user], 'payment_request',
                             f'Your downpayment is now ₱{new:,.2f} because the project price changed. '
                             'The same payment link asks for the new amount.', link=f'/pay/{req.token}')


def _payment_request_by_token(token):
    return (ProjectPaymentRequest.objects.select_related('project__booking__user')
            .filter(token=token).first())


@api_view(['GET'])
@permission_classes([AllowAny])
def project_payment_detail(request, token):
    """
    GET /api/project-payments/<token>/
    What the /pay/<token> page shows. Anyone with the link can see and pay it
    (staff send it over Messenger/SMS; a family member may pay), so only show what the payer needs.
    """
    req = _payment_request_by_token(token)
    if not req:
        return Response({'error': 'This payment link is not valid.'}, status=status.HTTP_404_NOT_FOUND)
    req = paymongo.sync_project_request_payment(req)
    booking = req.project.booking
    return Response({
        **{k: v for k, v in payment_request_data(req).items() if k != 'pay_url'},
        'customer_first_name': booking.user.first_name or booking.user.username,
        'service': booking.get_service_type_display(),
        'booking_id': booking.id,
        'project_total': float(req.project.total_price),
        'project_balance': float(req.project.remaining_balance),
    })


@api_view(['POST'])
@permission_classes([AllowAny])
def project_payment_checkout(request, token):
    """POST /api/project-payments/<token>/checkout/ -> {checkout_url} on PayMongo."""
    req = _payment_request_by_token(token)
    if not req:
        return Response({'error': 'This payment link is not valid.'}, status=status.HTTP_404_NOT_FOUND)
    req = paymongo.sync_project_request_payment(req)
    if req.status != 'PENDING':
        return Response({'error': f'This payment is already {req.get_status_display().lower()}.'},
                        status=status.HTTP_400_BAD_REQUEST)
    if req.project.booking.status == 'Cancelled':
        # Belt and braces: cancelling a booking withdraws its links, but never take money for a cancelled job
        return Response({'error': 'This booking was cancelled, so this payment link no longer works.'},
                        status=status.HTTP_400_BAD_REQUEST)
    try:
        url = paymongo.open_session_url(req.paymongo_checkout_id)
        if not url:
            page = f"{settings.FRONTEND_URL}/pay/{req.token}"
            session_id, url = paymongo.create_project_payment_session(
                req, success_url=f"{page}?done=1", cancel_url=page)
            req.paymongo_checkout_id = session_id
            req.save(update_fields=['paymongo_checkout_id'])
    except paymongo.PayMongoError as e:
        return Response({'error': str(e)}, status=status.HTTP_502_BAD_GATEWAY)
    return Response({'checkout_url': url})


# ─────────────────────────────────────────────────────────────────────────────
# Forgot / Reset Password (no email required)
# ─────────────────────────────────────────────────────────────────────────────

@api_view(['POST'])
def upload_design_image(request):
    """
    POST /api/upload-design-image/
    Accepts a single image file, saves it to media/design_refs/, and returns its absolute URL.
    Used by the AI Designer to persist the garden background photo before creating a GardenDesign.
    """
    if not request.user or not request.user.is_authenticated:
        return Response({'error': 'Authentication required.'}, status=status.HTTP_401_UNAUTHORIZED)
    if 'image' not in request.FILES:
        return Response({'error': 'No image provided.'}, status=status.HTTP_400_BAD_REQUEST)

    from django.core.files.storage import default_storage

    # Re-encoded as JPEG: anything that isn't a real image is refused, and EXIF/GPS is stripped
    content, error = sanitize_image(request.FILES['image'])
    if error:
        return Response({'error': error}, status=status.HTTP_400_BAD_REQUEST)
    filename = f"design_refs/ref_{int(time.time())}_{secrets.token_hex(4)}.jpg"
    saved_path = default_storage.save(filename, content)

    # The storage's own address: this server's /media/… on disk, or the R2 bucket's (already absolute)
    url = request.build_absolute_uri(default_storage.url(saved_path))
    return Response({'url': url}, status=status.HTTP_201_CREATED)


RESET_SENT = ('If an account uses that email, we sent it a link to choose a new password. '
              'The link works for a few days and only once.')


@api_view(['POST'])
@permission_classes([AllowAny])
@throttle_classes([ScopedRateThrottle])
def password_reset_request(request):
    """
    POST /api/password-reset/  {email}
    Emails each active account with that address a one-time link:
    FRONTEND_URL/reset-password?uid=…&token=…  (Django's signed, single-use reset token).
    Always answers the same, so it can't be used to find out who has an account.
    """
    email = str(request.data.get('email') or '').strip()
    if not email:
        return Response({'error': 'Enter the email on your account.'}, status=status.HTTP_400_BAD_REQUEST)
    for user in User.objects.filter(email__iexact=email, is_active=True):
        if not user.has_usable_password() and user.is_staff:
            continue  # staff without a password are managed by the owner
        send_reset_email(user)   # a mail problem is logged, never shown (or who exists)
    return Response({'message': RESET_SENT})


def send_reset_email(user, by_owner=False):
    """
    Email the account a one-time link: FRONTEND_URL/reset-password?uid=…&token=… (Django's signed, single-use
    reset token). Used by "Forgot password" and by the owner's "Send reset link" (User accounts). True if sent.
    """
    from django.contrib.auth.tokens import default_token_generator
    from django.core.mail import send_mail
    from django.utils.encoding import force_bytes
    from django.utils.http import urlsafe_base64_encode

    uid = urlsafe_base64_encode(force_bytes(user.pk))
    link = f'{settings.FRONTEND_URL}/reset-password?uid={uid}&token={default_token_generator.make_token(user)}'
    brand = notifications.business_name()
    who_asked = ('The account administrator sent you this link to choose a new password for your {brand} account '
                 if by_owner else 'Someone (hopefully you) asked to reset the password for your {brand} account ')
    try:
        send_mail(f'{brand}: choose a new password',
                  f'Hi {user.first_name or user.username},\n\n'
                  + who_asked.format(brand=brand)
                  + f'"{user.username}". Choose a new one here:\n\n{link}\n\n'
                  'If you didn\'t expect this, ignore this email: your password stays the same.\n',
                  settings.DEFAULT_FROM_EMAIL, [user.email])
        return True
    except Exception:  # noqa: BLE001
        logger.exception('Password reset email to user #%s failed', user.pk)
        return False


password_reset_request.cls.throttle_scope = 'password_reset'


@api_view(['POST'])
@permission_classes([AllowAny])
@throttle_classes([ScopedRateThrottle])
def password_reset_confirm(request):
    """POST /api/password-reset/confirm/  {uid, token, new_password} → sets the password once."""
    from django.contrib.auth.password_validation import validate_password
    from django.contrib.auth.tokens import default_token_generator
    from django.core.exceptions import ValidationError
    from django.utils.encoding import force_str
    from django.utils.http import urlsafe_base64_decode

    invalid = Response({'error': 'This reset link is invalid or has already been used. Ask for a new one.'},
                       status=status.HTTP_400_BAD_REQUEST)
    try:
        user = User.objects.get(pk=force_str(urlsafe_base64_decode(str(request.data.get('uid') or ''))), is_active=True)
    except (User.DoesNotExist, ValueError, TypeError, OverflowError):
        return invalid
    if not default_token_generator.check_token(user, str(request.data.get('token') or '')):
        return invalid
    new_password = str(request.data.get('new_password') or '')
    try:
        validate_password(new_password, user)
    except ValidationError as e:
        return Response({'error': ' '.join(e.messages)}, status=status.HTTP_400_BAD_REQUEST)
    user.set_password(new_password)   # also makes the link stop working (the token covers the hash)
    user.save(update_fields=['password'])
    from .jwt_session import end_all_sessions
    end_all_sessions(user)   # a reset password means whoever had the old one is signed out everywhere
    return Response({'message': 'Your password was changed. You can sign in now.', 'username': user.username})


password_reset_confirm.cls.throttle_scope = 'password_reset_confirm'


def closed_account_rows(users):
    """User accounts → Closed: when it was closed and what was kept (business records), nothing personal."""
    from django.db.models import Count, Sum
    ids = [u.id for u in users]
    orders = {r['user']: r for r in Order.objects.filter(user__in=ids).values('user')
              .annotate(n=Count('id'), paid=Sum('total_price', filter=Q(payment_status='Paid')))}
    bookings = {r['user']: r['n'] for r in ServiceBooking.objects.filter(user__in=ids).values('user').annotate(n=Count('id'))}
    paid_projects = {r['booking__user']: r['paid'] for r in ProjectTracker.objects.filter(booking__user__in=ids)
                     .values('booking__user').annotate(paid=Sum(F('total_price') - F('remaining_balance')))}
    from .models import ProductReview, ServiceReview
    reviews = {}
    for model in (ServiceReview, ProductReview):
        for r in model.objects.filter(user__in=ids).values('user').annotate(n=Count('id')):
            reviews[r['user']] = reviews.get(r['user'], 0) + r['n']
    rows = []
    for u in users:
        o = orders.get(u.id, {})
        rows.append({
            'id': u.id, 'closed': True, 'date_joined': u.date_joined, 'closed_at': u.account_profile.closed_at,
            'orders': o.get('n', 0), 'bookings': bookings.get(u.id, 0), 'reviews': reviews.get(u.id, 0),
            'paid_total': float((o.get('paid') or 0) + (paid_projects.get(u.id) or 0)),
        })
    return rows


class UserViewSet(viewsets.ModelViewSet):
    queryset = User.objects.all().order_by('-date_joined')
    serializer_class = ManageUserSerializer
    
    def get_permissions(self):
        from rest_framework.permissions import BasePermission
        
        class IsSuperUser(BasePermission):
            def has_permission(self, request, view):
                return bool(request.user and request.user.is_superuser)
        
        self.permission_classes = [IsSuperUser]
        return super().get_permissions()

    # Closed accounts (the customer closed it: account_privacy.py) only show under "closed"
    OPEN_ACCOUNT = Q(account_profile__closed_at__isnull=True)
    USER_GROUPS = {
        'staff': Q(is_staff=True) | Q(is_superuser=True),
        'customers': Q(is_staff=False, is_superuser=False) & OPEN_ACCOUNT,
        'all': OPEN_ACCOUNT,
        'closed': ~OPEN_ACCOUNT,
    }
    USERS_PAGE = 30

    def list(self, request, *args, **kwargs):
        """
        ?page=N (with ?group=staff|customers|all and ?q=): one page of accounts plus each group's count,
        so the User accounts screen doesn't download every customer. Without ?page: the whole list.
        """
        params = request.query_params
        if 'page' not in params:
            return super().list(request, *args, **kwargs)
        qs = self.get_queryset().select_related('staff_profile')
        query = (params.get('q') or '').strip()
        if query:
            qs = qs.filter(Q(username__icontains=query) | Q(email__icontains=query) | Q(first_name__icontains=query)
                           | Q(last_name__icontains=query))
        counts = {key: qs.filter(rule).count() for key, rule in self.USER_GROUPS.items()}
        group = params.get('group') if params.get('group') in self.USER_GROUPS else 'staff'
        try:
            page = max(1, int(params.get('page')))
        except (TypeError, ValueError):
            page = 1
        rows = qs.filter(self.USER_GROUPS[group])
        if group == 'closed':
            rows = rows.order_by('-account_profile__closed_at')
        start = (page - 1) * self.USERS_PAGE
        chunk = list(rows[start:start + self.USERS_PAGE + 1])
        results = (closed_account_rows(chunk[:self.USERS_PAGE]) if group == 'closed'
                   else self.get_serializer(chunk[:self.USERS_PAGE], many=True).data)
        return Response({
            'results': results,
            'counts': counts, 'group': group, 'page': page, 'has_more': len(chunk) > self.USERS_PAGE,
        })

    def perform_create(self, serializer):
        user = serializer.save()
        activity.record(self.request.user, 'people', 'user_added',
                        f'Added {activity.name_of(user)} as {activity.role_of(user)}', link='/manage-users', user=user.id)

    def _not_yourself(self, instance, what):
        # The owner can't lock themselves out: another owner account has to do it
        if instance.pk == self.request.user.pk:
            from rest_framework.exceptions import ValidationError
            raise ValidationError({'error': f"You can't {what} your own account."})

    def _closed(self, instance):
        return bool(getattr(getattr(instance, 'account_profile', None), 'closed_at', None))

    def perform_update(self, serializer):
        data = self.request.data
        if self._closed(serializer.instance):
            # Re-enabling would bring back a sign-in for a person whose details were erased at their request
            from rest_framework.exceptions import ValidationError
            raise ValidationError({'error': 'The customer closed this account. It can’t be changed or re-activated.'})
        if 'is_active' in data and str(data['is_active']).lower() in ('false', '0', ''):
            self._not_yourself(serializer.instance, 'deactivate')
        if (data.get('role') and data['role'] != 'SUPER_ADMIN') or (data.get('input_role') and data['input_role'] != 'admin'):
            self._not_yourself(serializer.instance, 'remove the owner role from')
        before = User.objects.select_related('staff_profile').get(pk=serializer.instance.pk)
        old_role, was_active = activity.role_of(before), before.is_active
        user = User.objects.select_related('staff_profile').get(pk=serializer.save().pk)
        who = activity.name_of(user)
        # The owner's optional "why" from the confirm dialog (not an account field): kept with the log entry
        reason = ' '.join(str(data.get('reason') or '').split())[:200]
        why = f' — reason: {reason}' if reason else ''
        if activity.role_of(user) != old_role:
            activity.record(self.request.user, 'people', 'role_changed',
                            f'Changed {who} from {old_role} to {activity.role_of(user)}{why}', link='/manage-users',
                            user=user.id, reason=reason)
        if user.is_active != was_active:
            activity.record(self.request.user, 'people', 'account_enabled' if user.is_active else 'account_disabled',
                            f'{"Re-enabled" if user.is_active else "Disabled"} the account of {who}{why}',
                            link='/manage-users', user=user.id, reason=reason)
        if self.request.data.get('password'):
            from .jwt_session import end_all_sessions
            end_all_sessions(user)   # the old password's sessions end with it
            activity.record(self.request.user, 'people', 'password_reset', f'Set a new password for {who} (signed out everywhere)',
                            link='/manage-users', user=user.id)

    def perform_destroy(self, instance):
        self._not_yourself(instance, 'delete')
        # Deleting cascades to everything the account points at: orders, bookings, payments, reviews.
        # Those are business records, so an account that has any is deactivated instead, never deleted.
        if self._closed(instance) or Order.objects.filter(user=instance).exists() \
                or ServiceBooking.objects.filter(user=instance).exists():
            from rest_framework.exceptions import ValidationError
            raise ValidationError({'error': 'This account has orders or bookings, which the business must keep. '
                                            'Deactivate it instead of deleting it.'})
        summary = f'Deleted the account of {activity.name_of(instance)} ({activity.role_of(instance)})'
        instance.delete()
        activity.record(self.request.user, 'people', 'user_deleted', summary, link='/manage-users')

    @action(detail=True, methods=['get'])
    def summary(self, request, pk=None):
        """
        GET /api/users/:id/summary/ — what deactivating the account or changing its role would touch, for the
        owner's confirm dialog. Warn-only: nothing here blocks the change.
          orders / bookings: {total, open}  (their own, as a customer)
          crew (field crew only): upcoming_jobs (assigned, not finished or cancelled), deliveries (assigned, not
          delivered or cancelled), cash_held: {orders, total} (COD cash not yet handed to the office)
        """
        user = self._open_account()
        from django.db.models import Sum
        from .account import profile_of
        orders = Order.objects.filter(user=user)
        bookings = ServiceBooking.objects.filter(user=user)
        closed_job = list(ServiceBooking.DONE_STATUSES) + ['Cancelled']
        projects = ProjectTracker.objects.filter(booking__user=user).exclude(booking__status='Cancelled')
        paid_orders = orders.filter(payment_status='Paid').aggregate(t=Sum('total_price'))['t'] or 0
        paid_projects = projects.aggregate(t=Sum(F('total_price') - F('remaining_balance')))['t'] or 0
        profile = profile_of(user)
        out = {
            'id': user.id,
            'phone': profile.phone,
            'last_login': user.last_login,
            'signed_out_everywhere_at': profile.signed_out_everywhere_at,
            'orders': {'total': orders.count(), 'open': orders.exclude(status__in=['Delivered', 'Cancelled']).count()},
            'bookings': {'total': bookings.count(), 'open': bookings.exclude(status__in=closed_job).count()},
            # Same rules as Reports / the Business overview: paid orders + what was paid on projects; owed = open
            # project balances (cancelled jobs left out)
            'money': {'paid': float(paid_orders + paid_projects),
                      'owed': float(projects.filter(remaining_balance__gt=0).aggregate(t=Sum('remaining_balance'))['t'] or 0)},
            'crew': None,
        }
        staff = getattr(user, 'staff_profile', None)
        if getattr(staff, 'role', None) == 'FIELD_CREW' and not user.is_superuser:
            from . import crew_sync
            held = cash.with_crew(user).aggregate(n=Count('id'), total=Sum('total_price'))
            month_start = timezone.localtime().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
            shifts = Attendance.objects.filter(staff=user, clock_in_time__gte=month_start, clock_out_time__isnull=False)
            on_shift = Attendance.objects.filter(staff=user, clock_in_time__isnull=False, clock_out_time__isnull=True).exists()
            out['crew'] = {
                'upcoming_jobs': user.assigned_bookings.exclude(status__in=closed_job).count(),
                'deliveries': Order.objects.filter(delivery_crew=user).exclude(status__in=['Delivered', 'Cancelled']).count(),
                'cash_held': {'orders': held['n'] or 0, 'total': float(held['total'] or 0)},
                'hours_this_month': round(sum(s.total_hours or 0 for s in shifts), 1),
                'on_shift': on_shift,
                'sync': {'state': crew_sync.state_of(staff, on_shift), 'at': staff.sync_at,
                         'waiting': staff.sync_waiting, 'failed': staff.sync_failed},
            }
        return Response(out)

    def _open_account(self):
        """The account in the URL; a closed account (the customer erased it) can't be looked into or changed."""
        user = self.get_object()
        if self._closed(user):
            from rest_framework.exceptions import ValidationError
            raise ValidationError({'error': 'The customer closed this account. It can’t be changed.'})
        return user

    @action(detail=True, methods=['patch'])
    def details(self, request, pk=None):
        """
        PATCH /api/users/:id/details/  {first_name?, last_name?, email?, phone?}
        The owner corrects an account's details, by the same rules as My account (account.py): a first name,
        one account per email (Forgot password finds accounts by it), a PH mobile number. The username is the
        sign-in name and stays as it is. One Activity Log entry says what changed.
        """
        from django.core.exceptions import ValidationError as DjangoValidationError
        from django.core.validators import validate_email
        from .account import NAME_MAX, email_taken, profile_of
        user = self._open_account()
        profile = profile_of(user)
        data, errors, changes = request.data, {}, {}
        for field in ('first_name', 'last_name'):
            if field in data:
                value = ' '.join(str(data.get(field) or '').split())
                if field == 'first_name' and not value:
                    errors[field] = 'Enter a first name.'
                elif len(value) > NAME_MAX:
                    errors[field] = f'Keep it under {NAME_MAX} characters.'
                elif value != getattr(user, field):
                    changes[field] = value
        if 'email' in data:
            email = str(data.get('email') or '').strip()
            if email != (user.email or ''):
                try:
                    validate_email(email)
                except DjangoValidationError:
                    errors['email'] = 'Enter a valid email address.'
                else:
                    if email_taken(email, user):
                        errors['email'] = 'Another account already uses this email.'
                    else:
                        changes['email'] = email
        phone = None
        if 'phone' in data:
            raw = str(data.get('phone') or '').strip()
            phone = '' if not raw else normalize_ph_mobile(raw)
            if phone is None:
                errors['phone'] = 'Enter a PH mobile number, e.g. 09171234567.'
            elif phone == profile.phone:
                phone = None
        if errors:
            return Response(errors, status=status.HTTP_400_BAD_REQUEST)

        parts, old, new = [], {}, {}
        if changes:
            for field, value in changes.items():
                old[field], new[field] = getattr(user, field), value
                setattr(user, field, value)
            user.save(update_fields=list(changes))
        if phone is not None:
            old['phone'], new['phone'] = profile.phone, phone
            profile.phone = phone
            profile.save(update_fields=['phone', 'updated_at'])
        if 'first_name' in new or 'last_name' in new:
            parts.append('name')
        if 'email' in new:
            parts.append(f'email ({old["email"] or "none"} → {new["email"]})')
        if 'phone' in new:
            parts.append('mobile number')
        if parts:
            activity.record(request.user, 'people', 'details_changed',
                            f'Updated the {", ".join(parts)} of {activity.name_of(user)}', link='/manage-users',
                            user=user.id, old=old, new=new)
        return Response({**self.get_serializer(user).data, 'phone': profile.phone, 'changed': sorted(new)})

    @action(detail=True, methods=['post'])
    def send_reset_link(self, request, pk=None):
        """POST /api/users/:id/send_reset_link/ — email them a one-time link to choose a new password."""
        user = self._open_account()
        if not user.is_active:
            return Response({'error': 'Re-activate the account first: a deactivated account can’t use the link.'},
                            status=status.HTTP_400_BAD_REQUEST)
        if not user.email:
            return Response({'error': 'This account has no email address. Add one under Details first.'},
                            status=status.HTTP_400_BAD_REQUEST)
        if not send_reset_email(user, by_owner=True):
            return Response({'error': 'The email could not be sent. Try again in a few minutes.'},
                            status=status.HTTP_502_BAD_GATEWAY)
        activity.record(request.user, 'people', 'reset_link_sent',
                        f'Sent {activity.name_of(user)} a password reset link', link='/manage-users', user=user.id)
        return Response({'message': f'Reset link sent to {user.email}.'})

    @action(detail=True, methods=['post'], url_path='sign_out_everywhere')
    def end_sessions(self, request, pk=None):
        """POST /api/users/:id/sign_out_everywhere/ — every device they're signed in on is signed out now
        (a lost phone, or a role change that should show at once). Their password stays the same."""
        user = self._open_account()
        if user.pk == request.user.pk:
            return Response({'error': 'For your own account, use My account → Sign out everywhere (it keeps this '
                                      'device signed in).'}, status=status.HTTP_400_BAD_REQUEST)
        from .jwt_session import end_all_sessions
        from .account import profile_of
        end_all_sessions(user)
        activity.record(request.user, 'people', 'signed_out_everywhere',
                        f'Signed {activity.name_of(user)} out on every device', link='/manage-users', user=user.id)
        return Response({'signed_out_everywhere_at': profile_of(user).signed_out_everywhere_at})

    HISTORY_PAGE = 30
    HISTORY_SHOW = ('all', 'account', 'actions', 'records')

    @action(detail=True, methods=['get'])
    def history(self, request, pk=None):
        """
        GET /api/users/:id/history/?show=all|account|actions|records&cursor=…
        One account's timeline, newest first, 30 at a time:
          account  done TO the account (Activity Log entries naming it: role, status, details, reset link, sign-outs)
          actions  done BY them (Activity Log entries they made: prices, sign-offs, their own email change…)
          records  their orders, bookings, shifts (clock in / out), deliveries and cash handed to the office
        → {results: [{key, at, group, type, text, by, reason}], next: cursor | null}
        The cursor is the last row's "time|key", so rows that share a time are never skipped or repeated.
        """
        from django.utils.dateparse import parse_datetime
        from .models import ActivityLog
        user = self._open_account()
        show =request.query_params.get('show') if request.query_params.get('show') in self.HISTORY_SHOW else 'all'
        limit = self.HISTORY_PAGE
        cursor_at, cursor_key = None, ''
        raw = str(request.query_params.get('cursor') or '')
        if '|' in raw:
            cursor_at, cursor_key = parse_datetime(raw.split('|', 1)[0]), raw.split('|', 1)[1]

        entries, more = [], False

        def take(qs, field, prefix, make):
            # Each source: its next limit + 1 rows after the cursor, in the timeline's order (time, then key).
            # Rows at exactly the cursor's time come next only if their key sorts below the cursor's key: same
            # source → lower pk; another source → by the key prefixes (none of them starts another one).
            nonlocal more
            if cursor_at:
                cprefix, _, cpk = cursor_key.partition(':')
                if prefix == cprefix:
                    tie = Q(**{field: cursor_at, 'pk__lt': int(cpk or 0)})
                elif f'{prefix}:' < f'{cprefix}:':
                    tie = Q(**{field: cursor_at})
                else:
                    tie = Q(pk__in=[])
                qs = qs.filter(Q(**{f'{field}__lt': cursor_at}) | tie)
            rows = list(qs.order_by(f'-{field}', '-pk')[:limit + 1])
            more = more or len(rows) > limit
            entries.extend(make(r) for r in rows[:limit])

        def log_row(group):
            def make(r):
                reason = (r.details or {}).get('reason') or ''
                text = r.summary
                # The log's summary carries the reason for the Activity Log page; here it has a line of its own
                if reason and text.endswith(f' — reason: {reason}'):
                    text = text[:-len(f' — reason: {reason}')]
                return {'key': f'log:{r.pk:010d}', 'at': r.created_at, 'group': group, 'type': r.action,
                        'text': text, 'by': activity.name_of(r.actor) if r.actor_id else 'System', 'reason': reason}
            return make

        logs = ActivityLog.objects.select_related('actor')
        if show in ('all', 'account'):
            take(logs.filter(details__user=user.id).exclude(actor=user), 'created_at', 'log', log_row('account'))
        if show in ('all', 'actions'):
            take(logs.filter(actor=user), 'created_at', 'log', log_row('actions'))
        if show in ('all', 'records'):
            def rec(prefix, at_field, kind, text):
                return lambda r: {'key': f'{prefix}:{r.pk:010d}', 'at': getattr(r, at_field), 'group': 'records',
                                  'type': kind, 'text': text(r), 'by': '', 'reason': ''}
            take(Order.objects.filter(user=user), 'created_at', 'order', rec('order', 'created_at', 'order', lambda o:
                 f'Placed order #{o.pk} · ₱{o.total_price:,.2f} · {o.status}, payment {o.payment_status.lower()}'))
            take(ServiceBooking.objects.filter(user=user), 'created_at', 'booking', rec('booking', 'created_at', 'booking', lambda b:
                 f'Booked {b.get_service_type_display()} (#{b.pk}) for {b.scheduled_date:%b %d, %Y} · {b.status}'))
            if user.is_staff:
                take(Attendance.objects.filter(staff=user, clock_in_time__isnull=False), 'clock_in_time', 'in',
                     rec('in', 'clock_in_time', 'clock_in', lambda a: f'Clocked in at {a.clock_in_address or "an unknown place"}'))
                take(Attendance.objects.filter(staff=user, clock_out_time__isnull=False), 'clock_out_time', 'out',
                     rec('out', 'clock_out_time', 'clock_out', lambda a: f'Clocked out at {a.clock_out_address or "an unknown place"}'
                         + (f' · {a.total_hours} h' if a.total_hours is not None else '')
                         + (f' · closed by the office: {a.close_note}' if a.closed_by_id else '')))
                take(Order.objects.filter(delivered_by=user, delivered_at__isnull=False), 'delivered_at', 'delivered',
                     rec('delivered', 'delivered_at', 'delivery', lambda o: f'Delivered order #{o.pk} to {o.customer_name}'
                         + (f' · collected ₱{o.total_price:,.2f} cash' if o.payment_method == 'cod' else '')))
                take(logs.filter(action='cash_received', details__crew=user.id), 'created_at', 'log', lambda r: {
                    'key': f'log:{r.pk:010d}', 'at': r.created_at, 'group': 'records', 'type': 'cash_handover',
                    'text': r.summary, 'by': activity.name_of(r.actor) if r.actor_id else 'System', 'reason': ''})

        # Newest first; past the cursor only; one row per key (a log row can match two sources)
        seen, rows = set(), []
        for e in sorted(entries, key=lambda e: (e['at'], e['key']), reverse=True):
            if e['key'] in seen or (cursor_at and (e['at'], e['key']) >= (cursor_at, cursor_key)):
                continue
            seen.add(e['key'])
            rows.append(e)
        more = more or len(rows) > limit
        rows = rows[:limit]
        nxt = f'{rows[-1]["at"].isoformat()}|{rows[-1]["key"]}' if more and rows else None
        return Response({'results': rows, 'next': nxt, 'show': show})

    @action(detail=True, methods=['get'])
    def activity_log(self, request, pk=None):
        """
        GET /api/users/:id/activity_log/
        Returns chronological log of recent customer/staff actions.
        """
        user = self.get_object()
        
        role = 'Customer'
        if user.is_superuser:
            role = 'Admin'
        elif user.is_staff:
            role = 'Staff'
            
        logs = []
        
        if role == 'Staff':
            attendances = Attendance.objects.filter(staff=user).order_by('-clock_in_time')[:10]
            for att in attendances:
                if att.clock_in_time:
                    logs.append({
                        'type': 'clock_in',
                        'timestamp': att.clock_in_time.isoformat(),
                        'details': f"Clocked in at {att.clock_in_address or 'Unknown location'}",
                        'booking_id': att.booking_id,
                        'booking_type': att.booking.service_type if att.booking else None
                    })
                if att.clock_out_time:
                    logs.append({
                        'type': 'clock_out',
                        'timestamp': att.clock_out_time.isoformat(),
                        'details': f"Clocked out at {att.clock_out_address or 'Unknown location'} (Total Hours: {att.total_hours})",
                        'booking_id': att.booking_id,
                        'booking_type': att.booking.service_type if att.booking else None
                    })
        else:
            # Customer bookings
            bookings = ServiceBooking.objects.filter(user=user).order_by('-created_at')[:10]
            for b in bookings:
                logs.append({
                    'type': 'booking',
                    'timestamp': b.created_at.isoformat() if b.created_at else None,
                    'details': f"Service Booking #{b.id} ({b.service_type}) - Status: {b.status} (Scheduled: {b.scheduled_date})",
                    'id': b.id
                })
            # Customer orders
            orders = Order.objects.filter(user=user).order_by('-created_at')[:10]
            for o in orders:
                logs.append({
                    'type': 'order',
                    'timestamp': o.created_at.isoformat() if o.created_at else None,
                    'details': f"Order #{o.id} - Total: ₱{o.total_price:,.2f} - Status: {o.status} - Payment: {o.payment_status}",
                    'id': o.id
                })
                
        # Sort logs by timestamp descending
        logs.sort(key=lambda x: x['timestamp'] or '', reverse=True)
        
        return Response({
            'user_id': user.id,
            'username': user.username,
            'role': role,
            'activity_logs': logs
        })



class NotificationViewSet(viewsets.ReadOnlyModelViewSet):
    """
    The signed-in user's notifications (newest first), 20 per page:
      GET  /notifications/?page=N        → {results, has_more, unread}
      GET  /notifications/unread_count/  → {unread, latest}  (cheap; the bell polls it)
      PATCH /notifications/<id>/mark_read/,  POST /notifications/mark_all_read/
    """
    serializer_class = NotificationSerializer
    permission_classes = [IsAuthenticated]
    PAGE_SIZE = 20

    def get_queryset(self):
        return Notification.objects.filter(user=self.request.user)

    def list(self, request, *args, **kwargs):
        try:
            page = max(1, int(request.query_params.get('page', 1)))
        except (TypeError, ValueError):
            page = 1
        start = (page - 1) * self.PAGE_SIZE
        rows = list(self.get_queryset()[start:start + self.PAGE_SIZE + 1])
        return Response({
            'results': self.get_serializer(rows[:self.PAGE_SIZE], many=True).data,
            'has_more': len(rows) > self.PAGE_SIZE,
            'unread': self.get_queryset().filter(is_read=False).count(),
        })

    @action(detail=False, methods=['get'])
    def unread_count(self, request):
        latest = self.get_queryset().values_list('timestamp', flat=True).first()
        return Response({'unread': self.get_queryset().filter(is_read=False).count(), 'latest': latest})

    @action(detail=True, methods=['patch'])
    def mark_read(self, request, pk=None):
        notif = self.get_object()
        notif.is_read = True
        notif.save(update_fields=['is_read'])
        return Response({'status': 'read'})

    @action(detail=False, methods=['post'])
    def mark_all_read(self, request):
        Notification.objects.filter(user=request.user, is_read=False).update(is_read=True)
        return Response({'status': 'all read'})


class AttendanceViewSet(viewsets.ModelViewSet):
    serializer_class = AttendanceSerializer
    permission_classes = [IsAuthenticated]

    def get_permissions(self):
        from rest_framework.permissions import BasePermission
        class IsStaffOrAdmin(BasePermission):
            def has_permission(self, request, view):
                return bool(request.user and request.user.is_authenticated and (request.user.is_staff or request.user.is_superuser))
        self.permission_classes = [IsStaffOrAdmin]
        return super().get_permissions()

    def get_queryset(self):
        qs = Attendance.objects.select_related('staff', 'booking', 'booking__user').order_by('-clock_in_time')
        if not self.request.user.is_superuser:
            qs = qs.filter(staff=self.request.user)
        if self.action == 'list':
            # ?from=&to= (YYYY-MM-DD, the shift's start day): the owner's screen asks for one period at a time
            # instead of every shift ever recorded. Without them, the whole list as before.
            params = self.request.query_params
            try:
                if params.get('from'):
                    qs = qs.filter(clock_in_time__date__gte=datetime.date.fromisoformat(params['from']))
                if params.get('to'):
                    qs = qs.filter(clock_in_time__date__lte=datetime.date.fromisoformat(params['to']))
            except ValueError:
                from rest_framework.exceptions import ValidationError
                raise ValidationError({'error': 'Dates must look like 2026-10-23.'})
            if params.get('forgotten') == '1':
                # Shifts nobody clocked out of (open longer than any real shift): the owner closes them
                qs = qs.filter(pk__in=field_work.forgotten_shifts().values('pk'))
        return qs

    @action(detail=True, methods=['post'])
    def close_shift(self, request, pk=None):
        """
        Owner: end a shift the crew member forgot to clock out of, at the real end time.
        {clock_out_time: ISO datetime, note?} — after the clock-in, not in the future, at most
        OPEN_SHIFT_MAX_HOURS long. The shift keeps who closed it and why; the activity log too.
        """
        if not request.user.is_superuser:
            return Response({'error': 'Only the owner can close a shift for someone else.'}, status=status.HTTP_403_FORBIDDEN)
        shift = self.get_object()
        if shift.clock_out_time is not None:
            return Response({'error': 'This shift is already closed.'}, status=status.HTTP_400_BAD_REQUEST)
        from django.utils import timezone
        from django.utils.dateparse import parse_datetime
        end = parse_datetime(str(request.data.get('clock_out_time') or ''))
        if end is None:
            return Response({'error': 'Pick the time the shift really ended.'}, status=status.HTTP_400_BAD_REQUEST)
        if timezone.is_naive(end):
            end = timezone.make_aware(end, timezone.get_current_timezone())
        longest = datetime.timedelta(hours=field_work.OPEN_SHIFT_MAX_HOURS)
        if not (shift.clock_in_time < end <= timezone.now()):
            return Response({'error': 'The end time must be after the clock-in and not in the future.'},
                            status=status.HTTP_400_BAD_REQUEST)
        if end - shift.clock_in_time > longest:
            return Response({'error': f'A shift can be at most {field_work.OPEN_SHIFT_MAX_HOURS} hours. Check the end time.'},
                            status=status.HTTP_400_BAD_REQUEST)
        note = ' '.join(str(request.data.get('note') or '').split())[:200]
        shift.clock_out_time = end
        shift.closed_by = request.user
        shift.close_note = note or 'Forgot to clock out'
        shift.save(update_fields=['clock_out_time', 'closed_by', 'close_note'])
        who = shift.staff.get_full_name() or shift.staff.username
        activity.record(request.user, 'people', 'shift_closed',
                        f"Closed {who}'s shift from {timezone.localtime(shift.clock_in_time):%b %d %I:%M %p} at "
                        f"{timezone.localtime(end):%I:%M %p} ({shift.total_hours} h): {shift.close_note}",
                        link='/admin-attendance', shift=shift.id)
        return Response(AttendanceSerializer(shift, context={'request': request}).data)

    @action(detail=False, methods=['get'])
    def current(self, request):
        """GET /api/attendance/current/ - Get the active clock-in session of the staff member"""
        active_session = Attendance.objects.filter(staff=request.user, clock_out_time__isnull=True).first()
        if active_session:
            return Response({
                'clocked_in': True,
                'attendance': AttendanceSerializer(active_session, context={'request': request}).data
            })
        return Response({
            'clocked_in': False,
            'attendance': None
        })

    @action(detail=False, methods=['post'])
    def clock_in(self, request):
        """POST /api/attendance/clock_in/"""
        from django.utils import timezone

        user = request.user
        if Attendance.objects.filter(staff=user, clock_out_time__isnull=True).exists():
            return Response({'error': 'You are already clocked in. Please clock out first.'}, status=status.HTTP_400_BAD_REQUEST)

        booking_id = request.data.get('booking_id')
        latitude = request.data.get('latitude')
        longitude = request.data.get('longitude')
        address = request.data.get('address') or request.data.get('clock_in_address')
        photo_data = request.data.get('photo') or request.data.get('clock_in_photo_url')

        try:
            latitude = float(latitude) if latitude is not None else None
            longitude = float(longitude) if longitude is not None else None
        except (ValueError, TypeError):
            latitude = None
            longitude = None

        # Clocking in to a job: it must be open, assigned to this crew member,
        # and — when the site has a GPS pin — the crew member must be on site.
        if booking_id:
            from .models import ServiceBooking
            try:
                booking = ServiceBooking.objects.get(id=booking_id)
            except (ServiceBooking.DoesNotExist, ValueError, TypeError):
                return Response({'error': 'Booking not found.'}, status=status.HTTP_404_NOT_FOUND)
            role = getattr(getattr(user, 'staff_profile', None), 'role', None)
            if role == 'FIELD_CREW' and not booking.assigned_crew.filter(pk=user.pk).exists():
                return Response({'error': f'You are not assigned to Booking #{booking.id}.'},
                                status=status.HTTP_403_FORBIDDEN)
            # Confirmed and due today (or already under way): see field_work.start_job_error
            not_now = field_work.start_job_error(booking)
            if not_now:
                return Response({'error': not_now}, status=status.HTTP_400_BAD_REQUEST)
            if booking.site_lat is not None and booking.site_lng is not None:
                if latitude is None or longitude is None:
                    return Response({'error': 'Location is required to clock in to this job. Enable GPS and try again.'},
                                    status=status.HTTP_400_BAD_REQUEST)
                dist_m = _haversine(latitude, longitude, booking.site_lat, booking.site_lng)
                if dist_m > SITE_RADIUS_M:
                    return Response(
                        {'error': f'You are {dist_m:.0f} m from the job site. You must be within {SITE_RADIUS_M} m to clock in.'},
                        status=status.HTTP_400_BAD_REQUEST,
                    )

        try:
            with transaction.atomic():
                attendance = Attendance(
                    staff=user,
                    booking_id=booking_id,
                    clock_in_time=offline.action_time(request),   # when they tapped it, even if sent later
                    latitude=latitude,
                    longitude=longitude,
                    clock_in_address=address
                )

                if photo_data:
                    # Always a re-encoded .jpg, checked from its bytes (file_checks.py): the type in the
                    # data URL is never trusted, so nothing but a real photo is ever saved
                    if isinstance(photo_data, str):
                        clean, problem = image_from_data_url(photo_data)
                    else:
                        problem = image_problem(photo_data) if hasattr(photo_data, 'read') else 'Take the photo again.'
                        clean, problem = (None, problem) if problem else sanitize_image(photo_data)
                    if problem:
                        return Response({'error': problem}, status=status.HTTP_400_BAD_REQUEST)
                    clean.name = f"clock_in_{user.id}_{int(timezone.now().timestamp())}.jpg"
                    attendance.clock_in_photo_url.save(clean.name, clean, save=False)

                attendance.save()

                # Auto-update status to Installing if not already there, since active work is happening
                if booking_id:
                    try:
                        from .models import ServiceBooking
                        booking = ServiceBooking.objects.get(id=booking_id)
                        if booking.status in ['Pending', 'Preparing']:
                            booking.status = 'Installing'
                            booking.save()
                    except Exception:
                        pass
        except Exception as e:
            return Response({'error': f'Transaction failed: {str(e)}'}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

        return Response(AttendanceSerializer(attendance, context={'request': request}).data, status=status.HTTP_201_CREATED)

    @action(detail=False, methods=['post'])
    def clock_out(self, request):
        """POST /api/attendance/clock_out/"""
        from django.utils import timezone

        user = request.user
        active_session = Attendance.objects.filter(staff=user, clock_out_time__isnull=True).first()
        if not active_session:
            return Response({'error': 'No active clock-in session found. Please clock in first.'}, status=status.HTTP_400_BAD_REQUEST)

        latitude = request.data.get('latitude')
        longitude = request.data.get('longitude')
        address = request.data.get('address') or request.data.get('clock_out_address')
        photo_data = request.data.get('photo') or request.data.get('clock_out_photo_url')

        try:
            with transaction.atomic():
                try:
                    if latitude is not None:
                        active_session.latitude = float(latitude)
                    if longitude is not None:
                        active_session.longitude = float(longitude)
                except (ValueError, TypeError):
                    pass

                # When they tapped it (sent later if the phone was offline), never before clocking in
                active_session.clock_out_time = max(offline.action_time(request), active_session.clock_in_time)
                active_session.clock_out_address = address

                if photo_data:
                    # Always a re-encoded .jpg, checked from its bytes (file_checks.py): the type in the
                    # data URL is never trusted, so nothing but a real photo is ever saved
                    if isinstance(photo_data, str):
                        clean, problem = image_from_data_url(photo_data)
                    else:
                        problem = image_problem(photo_data) if hasattr(photo_data, 'read') else 'Take the photo again.'
                        clean, problem = (None, problem) if problem else sanitize_image(photo_data)
                    if problem:
                        return Response({'error': problem}, status=status.HTTP_400_BAD_REQUEST)
                    clean.name = f"clock_out_{user.id}_{int(timezone.now().timestamp())}.jpg"
                    active_session.clock_out_photo_url.save(clean.name, clean, save=False)

                active_session.save()

                # Booking status transitions are managed explicitly via the Staff Dashboard.
                # Clock-out saves the attendance record only — no automatic status side-effects.

        except Exception as e:
            return Response({'error': f'Transaction failed: {str(e)}'}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

        return Response(AttendanceSerializer(active_session, context={'request': request}).data, status=status.HTTP_200_OK)


# ───────────────────────────────────────────────────────────────
# AI Garden Designer — moved to garden_ai.py (hybrid Gemini + smart layout engine).
# Re-exported here for existing imports.
# ───────────────────────────────────────────────────────────────
from .garden_ai import (  # noqa: E402,F401
    AILayoutThrottle, GardenDesignSchema, GenerateLayoutsView, PlantArrangement, PlantCostBreakdown,
)


class ServiceReviewViewSet(viewsets.ModelViewSet):
    serializer_class = ServiceReviewSerializer
    http_method_names = ['get', 'post', 'head', 'options']

    def get_permissions(self):
        if self.action == 'public':
            return [AllowAny()]
        return [IsAuthenticated()]

    def get_queryset(self):
        user = self.request.user
        if not user.is_authenticated:
            return ServiceReview.objects.none()
        if user.is_staff or user.is_superuser:
            return ServiceReview.objects.select_related('booking', 'user').all()
        return ServiceReview.objects.filter(user=user).select_related('booking')

    @action(detail=False, methods=['get'], permission_classes=[AllowAny])
    def public(self, request):
        reviews = (
            ServiceReview.objects
            .filter(is_public=True, is_hidden=False)
            .select_related('booking', 'user')
            .prefetch_related('booking__assigned_crew')
            .order_by('-created_at')[:12]
        )
        serializer = self.get_serializer(reviews, many=True)
        return Response(serializer.data)


class ProductReviewViewSet(viewsets.ModelViewSet):
    """
    GET  /api/product-reviews/                      Own reviews (staff/admin → all)
    POST /api/product-reviews/                      Review a delivered order item
    GET  /api/product-reviews/public/?product=<id>  Public reviews, optionally for one product
    """
    serializer_class = ProductReviewSerializer
    http_method_names = ['get', 'post', 'head', 'options']

    def get_permissions(self):
        if self.action == 'public':
            return [AllowAny()]
        return [IsAuthenticated()]

    def get_queryset(self):
        user = self.request.user
        if not user.is_authenticated:
            return ProductReview.objects.none()
        qs = ProductReview.objects.select_related('product', 'user', 'order_item')
        if user.is_staff or user.is_superuser:
            return qs.all()
        return qs.filter(user=user)

    @action(detail=False, methods=['get'], permission_classes=[AllowAny])
    def public(self, request):
        reviews = (
            ProductReview.objects
            .filter(is_public=True, is_hidden=False)
            .select_related('product', 'user', 'order_item')
        )
        product_id = request.query_params.get('product')
        if product_id:
            if not product_id.isdigit():
                return Response({'error': 'product must be a numeric id.'}, status=status.HTTP_400_BAD_REQUEST)
            reviews = reviews.filter(product_id=product_id)
        serializer = self.get_serializer(reviews.order_by('-created_at')[:20], many=True)
        return Response(serializer.data)


# ─────────────────────────────────────────────────────────────────────────────
# Project Tracker endpoints
# ─────────────────────────────────────────────────────────────────────────────

class ProjectTrackerViewSet(viewsets.ModelViewSet):
    """
    GET    /api/projects/                           List all trackers
                                                    (staff/admin → all;
                                                     customer → own bookings only)
    GET    /api/projects/<id>/                      Full detail with history & media
    POST   /api/projects/                           Create tracker  [admin/staff]
    PATCH  /api/projects/<id>/                      Edit fields     [admin/staff]
    PATCH  /api/projects/<id>/update-status/        Advance pipeline status,
                                                    auto-log & recompute %  [admin/staff]
    POST   /api/projects/<id>/upload-media/         Attach a progress photo  [staff]
    """
    permission_classes = [IsAuthenticated]

    def get_serializer_class(self):
        if self.action == 'list':
            return ProjectTrackerListSerializer
        return ProjectTrackerSerializer

    def get_queryset(self):
        user = self.request.user
        qs = ProjectTracker.objects.select_related(
            'booking', 'booking__user', 'supervisor',
        ).prefetch_related(
            'history_logs',
            'history_logs__trigger_user',
            'progress_media',
            'progress_media__uploader',
        )
        if work_queues.is_field_crew(user):
            # Crew see the projects of their own jobs, not every customer's prices and payments
            return qs.filter(booking__assigned_crew=user).distinct()
        if user.is_staff or user.is_superuser:
            return qs.all()
        # Customers see only the tracker linked to their own bookings
        return qs.filter(booking__user=user)

    def get_permissions(self):
        # Write operations (create / edit / status advance) require admin/staff
        if self.action in ('create', 'update', 'partial_update', 'destroy', 'update_status', 'record_payment',
                           'cancel_payment_request', 'email_payment_request', 'board', 'board_export'):
            return [IsAuthenticated(), IsOfficeAdmin()]
        return [IsAuthenticated()]

    def perform_create(self, serializer):
        tracker = serializer.save()
        ProjectHistoryLog.objects.create(
            project=tracker,
            status_reached=tracker.status,
            trigger_user=self.request.user,
            remarks='Project tracker initialized.',
        )

    def perform_update(self, serializer):
        old_price = serializer.instance.total_price
        # The end date: a date the office types is theirs; clearing it goes back to the work estimate (duration.py)
        if 'estimated_end_date' in serializer.validated_data:
            typed = serializer.validated_data['estimated_end_date']
            serializer.validated_data['end_date_source'] = 'office' if typed else 'auto'
        tracker = serializer.save()
        if tracker.end_date_source == 'auto' and 'estimated_end_date' in serializer.validated_data:
            duration.refresh(tracker.booking)
            tracker.refresh_from_db()
        if tracker.total_price != old_price:
            ProjectHistoryLog.objects.create(
                project=tracker, status_reached=tracker.status, trigger_user=self.request.user,
                remarks=f"Contract price changed: ₱{old_price:,.2f} → ₱{tracker.total_price:,.2f}",
            )
            activity.record(self.request.user, 'money', 'contract_price_changed',
                            f'Changed the contract price of booking #{tracker.booking_id}: '
                            f'₱{old_price:,.2f} → ₱{tracker.total_price:,.2f}',
                            link=notifications.booking_office_path(tracker.booking_id), booking=tracker.booking_id)
            reprice_downpayment(tracker, self.request.user)

    # ── GET /api/projects/board/ ─────────────────────────────────────────────
    @action(detail=False, methods=['get'])
    def board(self, request):
        """Projects board for the office and the owner (project_board.py): every project with both
        progress measures, crew, dates, money and delay flags. ?scope=open|finished|cancelled|all
        &delayed=1 &owing=1 &crew=<id> &service= &q= &page= &page_size="""
        return Response(project_board.board(request.query_params))

    # ── GET /api/projects/board/export/ ──────────────────────────────────────
    @action(detail=False, methods=['get'], url_path='board/export')
    def board_export(self, request):
        """The board as CSV, with the same filters and no paging."""
        header, rows = project_board.board_csv(request.query_params)
        return work_queues.csv_response(header, rows, f'projects-{timezone.localdate():%Y%m%d}.csv')

    # ── GET /api/projects/supervisor-options/ ────────────────────────────────
    @action(detail=False, methods=['get'], url_path='supervisor-options')
    def supervisor_options(self, request):
        crew = User.objects.filter(
            staff_profile__role='FIELD_CREW',
            is_active=True,
        ).select_related('staff_profile').order_by('first_name', 'username')
        return Response([
            {
                'id': u.id,
                'name': f"{u.first_name} {u.last_name}".strip() or u.username,
            }
            for u in crew
        ])

    # ── PATCH /api/projects/<id>/update-status/ ──────────────────────────────
    @action(detail=True, methods=['patch'], url_path='update-status')
    def update_status(self, request, pk=None):
        tracker = self.get_object()

        new_status = (request.data.get('status') or '').strip()
        remarks = (request.data.get('remarks') or '').strip()

        valid_statuses = dict(ProjectTracker.STATUS_CHOICES)
        if not new_status or new_status not in valid_statuses:
            return Response(
                {
                    'error': 'Invalid or missing status.',
                    'valid_choices': list(valid_statuses.keys()),
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        previous_status = tracker.status
        tracker.status = new_status
        tracker.save()  # progress_percentage auto-recomputed inside save()

        # Append an immutable audit log entry for this transition
        ProjectHistoryLog.objects.create(
            project=tracker,
            status_reached=new_status,
            trigger_user=request.user,
            remarks=remarks,
        )

        # Completing the project from the tracker is the same office-admin sign-off
        # as approving the booking, so keep the booking status in step.
        booking = tracker.booking
        if new_status in ('COMPLETED', 'CUSTOMER_FEEDBACK') and booking.status not in ('Finished', 'Cancelled'):
            booking.status = 'Finished'
            booking.save()
            _draft_portfolio(booking, request.user)

        logger.info(
            "ProjectTracker #%s: %s → %s by user #%s",
            tracker.pk, previous_status, new_status, request.user.pk,
        )

        serializer = ProjectTrackerSerializer(
            tracker, context={'request': request}
        )
        return Response(serializer.data)

    # ── POST /api/projects/<id>/record-payment/ ──────────────────────────────
    @action(detail=True, methods=['post'], url_path='record-payment')
    def record_payment(self, request, pk=None):
        """
        Record a payment received in person: {kind: 'downpayment' | 'balance' | 'other', method, remarks}.
        Downpayment and full balance are worked out by billing.py; only 'other' (a partial payment) sends an amount.
        Open payment links the payment covers are withdrawn, so the customer is never asked twice.
        """
        from decimal import Decimal, InvalidOperation
        tracker = self.get_object()
        kind = str(request.data.get('kind') or billing.OTHER)
        amount = None
        if kind == billing.OTHER:
            try:
                amount = Decimal(str(request.data.get('amount'))).quantize(Decimal('0.01'))
            except (InvalidOperation, TypeError, ValueError):
                return Response({'error': 'amount must be a number.'}, status=status.HTTP_400_BAD_REQUEST)
            if amount <= 0:
                return Response({'error': 'amount must be greater than zero.'}, status=status.HTTP_400_BAD_REQUEST)
        elif kind not in billing.REQUEST_KINDS:
            return Response({'error': 'kind must be downpayment, balance or other.'}, status=status.HTTP_400_BAD_REQUEST)
        method = request.data.get('method') or 'cash'
        if method not in dict(ProjectPayment.METHODS) or method == 'online':
            return Response({'error': 'method must be cash, bank, ewallet or other.'}, status=status.HTTP_400_BAD_REQUEST)
        note = (request.data.get('remarks') or '').strip()[:300]
        with transaction.atomic():
            # Locked so two people recording at once can't take the balance below zero
            tracker = ProjectTracker.objects.select_for_update().get(pk=tracker.pk)
            if amount is None:
                try:
                    amount = billing.cash_amount_for(tracker, kind)
                except billing.BillingError as e:
                    return Response({'error': str(e)}, status=status.HTTP_400_BAD_REQUEST)
            if amount > tracker.remaining_balance:
                return Response(
                    {'error': f'amount exceeds the remaining balance of ₱{tracker.remaining_balance:,.2f}.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            tracker.remaining_balance -= amount
            tracker.save()
            ProjectPayment.objects.create(project=tracker, amount=amount, method=method, received_by=request.user,
                                          note=note, paid_at=timezone.now())
            what = {billing.DOWNPAYMENT: 'downpayment ', billing.BALANCE: 'full balance '}.get(kind, '')
            ProjectHistoryLog.objects.create(
                project=tracker, status_reached=tracker.status, trigger_user=request.user,
                remarks=f"Payment received ({what}{dict(ProjectPayment.METHODS)[method].lower()}): ₱{amount:,.2f} "
                        f"(balance ₱{tracker.remaining_balance:,.2f})" + (f" — {note}" if note else ''),
            )
        # The links this payment covers: the downpayment link, or every link once the balance is paid
        covered = tracker.payment_requests.filter(status='PENDING')
        if kind == billing.DOWNPAYMENT:
            covered = covered.filter(kind=billing.DOWNPAYMENT)
        elif tracker.remaining_balance > 0:
            covered = covered.none()
        for req in list(covered):
            withdraw_payment_request(req, request.user, f'Payment link withdrawn: paid in person '
                                                        f'(₱{req.amount:,.2f} — {req.label})')
        activity.record(request.user, 'money', 'payment_recorded',
                        f'Recorded a ₱{amount:,.2f} payment on booking #{tracker.booking_id} '
                        f'(balance now ₱{tracker.remaining_balance:,.2f})' + (f' — {note}' if note else ''),
                        link=notifications.booking_office_path(tracker.booking_id),
                        booking=tracker.booking_id, amount=str(amount))
        notifications.payment_receipt(tracker.booking, amount, note, tracker.remaining_balance)
        return Response(ProjectTrackerSerializer(tracker, context={'request': request}).data)

    # ── GET/POST /api/projects/<id>/payment-requests/ ────────────────────────
    @action(detail=True, methods=['get', 'post'], url_path='payment-requests')
    def payment_requests(self, request, pk=None):
        """List a project's payment requests, or (office admin) ask the customer for the downpayment or the
        balance: {kind: 'downpayment' | 'balance'}. The amount is worked out by billing.py, never sent."""
        tracker = self.get_object()
        if request.method == 'GET':
            return Response([payment_request_data(r) for r in tracker.payment_requests.all()])

        if not IsOfficeAdmin().has_permission(request, self):
            return Response({'error': 'Office admins only.'}, status=status.HTTP_403_FORBIDDEN)
        try:
            req, sent, email_message = create_payment_request(tracker, str(request.data.get('kind') or ''), request.user)
        except billing.BillingError as e:
            return Response({'error': str(e)}, status=status.HTTP_400_BAD_REQUEST)
        return Response({**payment_request_data(req), 'email_sent': sent, 'email_message': email_message},
                        status=status.HTTP_201_CREATED)

    # ── POST /api/projects/<id>/payment-requests/<req_id>/send-email/ ────────
    @action(detail=True, methods=['post'], url_path=r'payment-requests/(?P<req_id>\d+)/send-email')
    def email_payment_request(self, request, pk=None, req_id=None):
        tracker = self.get_object()
        req = get_object_or_404(tracker.payment_requests, pk=req_id)
        if req.status != 'PENDING':
            return Response({'error': f'This request is already {req.get_status_display().lower()}.'},
                            status=status.HTTP_400_BAD_REQUEST)
        sent, email_message = send_payment_request_email(req)
        if not sent:
            return Response({'error': email_message}, status=status.HTTP_502_BAD_GATEWAY)
        return Response({**payment_request_data(req), 'email_sent': True, 'email_message': email_message})

    # ── POST /api/projects/<id>/payment-requests/<req_id>/cancel/ ────────────
    @action(detail=True, methods=['post'], url_path=r'payment-requests/(?P<req_id>\d+)/cancel')
    def cancel_payment_request(self, request, pk=None, req_id=None):
        tracker = self.get_object()
        req = get_object_or_404(tracker.payment_requests, pk=req_id)
        req = paymongo.sync_project_request_payment(req)  # don't cancel something already paid
        if req.status != 'PENDING':
            return Response({'error': f'This request is already {req.get_status_display().lower()}.'},
                            status=status.HTTP_400_BAD_REQUEST)
        req.status = 'CANCELLED'
        req.save(update_fields=['status'])
        if req.paymongo_checkout_id:
            paymongo.expire_checkout_session(req.paymongo_checkout_id)
        ProjectHistoryLog.objects.create(
            project=tracker, status_reached=tracker.status, trigger_user=request.user,
            remarks=f"Payment request cancelled: ₱{req.amount:,.2f} — {req.label}",
        )
        activity.record(request.user, 'money', 'payment_request_cancelled',
                        f'Cancelled the ₱{req.amount:,.2f} payment request on booking #{tracker.booking_id} — {req.label}',
                        link=notifications.booking_office_path(tracker.booking_id), booking=tracker.booking_id)
        notifications.payment_request_withdrawn(req)
        return Response(payment_request_data(req))

    # ── POST /api/projects/<id>/upload-media/ ────────────────────────────────
    @action(detail=True, methods=['post'], url_path='upload-media')
    def upload_media(self, request, pk=None):
        # Field crew and admin can both upload photos; customers cannot
        if not (request.user.is_staff or request.user.is_superuser):
            return Response(
                {'error': 'Staff access required to upload progress media.'},
                status=status.HTTP_403_FORBIDDEN,
            )

        tracker = self.get_object()
        role = getattr(getattr(request.user, 'staff_profile', None), 'role', None)
        if role == 'FIELD_CREW' and not tracker.booking.assigned_crew.filter(pk=request.user.pk).exists():
            return Response({'error': 'You are not assigned to this project.'}, status=status.HTTP_403_FORBIDDEN)

        construction_phase = (
            request.data.get('construction_phase') or ''
        ).strip().upper()
        description = (request.data.get('description') or '').strip()
        location = (request.data.get('location') or '').strip()
        file_obj = request.FILES.get('file')

        if construction_phase not in ('BEFORE', 'DURING', 'AFTER'):
            return Response(
                {'error': "construction_phase must be 'BEFORE', 'DURING', or 'AFTER'."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not file_obj:
            return Response(
                {'error': 'A file upload is required (multipart field name: file).'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        clean, error = sanitize_image(file_obj)  # strips EXIF/GPS metadata
        if error:
            return Response({'error': error}, status=status.HTTP_400_BAD_REQUEST)

        media = ProjectProgressMedia(
            project=tracker,
            construction_phase=construction_phase,
            uploader=request.user,
            description=description,
            location=location,
        )
        media.file_path.save(f'project_{tracker.id}_{construction_phase.lower()}.jpg', clean, save=False)
        media.save()

        serializer = ProjectProgressMediaSerializer(
            media, context={'request': request}
        )
        return Response(serializer.data, status=status.HTTP_201_CREATED)
