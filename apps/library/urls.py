from . import account, account_privacy, signout
from django.urls import path, include
from rest_framework import routers

from .views import generate_depth
from .addresses import SavedAddressViewSet, address_areas, address_locate
from .site_survey import sun_map_view
from .cart import my_cart
from .share import design_share, shared_design
from .proposal import design_proposal
from .crew_location import arrived, live_locations, report_location
from .views_crew import CrewTimeOffViewSet
from .crew_sync import crew_sync
from .analytics import income_analytics
from .portfolio import BusinessCredentialViewSet, PortfolioViewSet
from .funnel import funnel_summary, record_funnel_event
from .garden_ai import ai_designer_health, layout_place, layout_review, photo_objects, scan_zones
from . import push
from .overview import business_overview
from .reports import balances, crew_output, customer_areas, money_in
from .views_office import activity_list, business_profile, cash_overview, cash_receive
from .model_uploads import (inventory_model_detail, inventory_models, model_file, model_upload_confirm,
                            model_upload_url)
from .pricing import budget_suggestion, pricing_estimate, pricing_settings, quick_estimate
from .reviews import moderate_review, review_highlights, review_moderation_list
from .views_api import (
    InventoryItemViewSet, GardenDesignViewSet, RegisterView, BlackoutDateViewSet,
    ServiceBookingViewSet, checkout, OrderViewSet, create_checkout_session,
    paymongo_webhook, order_receipt, project_payment_detail, project_payment_checkout,
    password_reset_request, password_reset_confirm, UserViewSet, AttendanceViewSet,
    NotificationViewSet, GenerateLayoutsView, upload_design_image, ServiceReviewViewSet,
    ProjectTrackerViewSet, ProductReviewViewSet,
)

router = routers.DefaultRouter()
router.register(r'inventory', InventoryItemViewSet)
router.register(r'designs', GardenDesignViewSet)
router.register(r'blackout-dates', BlackoutDateViewSet)
router.register(r'bookings', ServiceBookingViewSet)
router.register(r'orders', OrderViewSet, basename='order')
router.register(r'users', UserViewSet, basename='user')
router.register(r'attendance', AttendanceViewSet, basename='attendance')
router.register(r'notifications', NotificationViewSet, basename='notification')
router.register(r'reviews', ServiceReviewViewSet, basename='review')
router.register(r'product-reviews', ProductReviewViewSet, basename='product-review')
router.register(r'projects', ProjectTrackerViewSet, basename='project')
router.register(r'portfolio', PortfolioViewSet, basename='portfolio')
router.register(r'business-credentials', BusinessCredentialViewSet, basename='business-credential')
router.register(r'addresses', SavedAddressViewSet, basename='address')
router.register(r'crew-time-off', CrewTimeOffViewSet, basename='crew-time-off')

urlpatterns = [
    path('inventory-models/', inventory_models, name='inventory-models'),   # office: uploaded .glb models
    path('inventory-models/upload-url/', model_upload_url, name='inventory-model-upload-url'),   # R2 step 1
    path('inventory-models/confirm/', model_upload_confirm, name='inventory-model-confirm'),      # R2 step 2
    path('inventory-models/<int:pk>/', inventory_model_detail, name='inventory-model-detail'),
    path('model-files/<str:file_name>', model_file, name='model-file'),     # the .glb (3D Studio)
    path('', include(router.urls)),
    path('address-areas/', address_areas, name='address-areas'),
    path('address-locate/', address_locate, name='address-locate'),   # pin → town & barangay
    path('me/', account.me, name='me'),
    path('me/password/', account.change_password, name='me-password'),
    path('me/email/', account.change_email, name='me-email'),
    path('me/privacy/', account_privacy.privacy, name='me-privacy'),
    path('me/privacy/accept/', account_privacy.accept_notice, name='me-privacy-accept'),
    path('me/export/', account_privacy.export, name='me-export'),
    path('me/close/', account_privacy.close, name='me-close'),
    path('me/sign-out-everywhere/', signout.sign_out_everywhere, name='me-sign-out-everywhere'),
    path('crew-location/', report_location, name='crew-location'),
    path('crew-location/live/', live_locations, name='crew-location-live'),
    path('crew-location/arrived/', arrived, name='crew-arrived'),
    path('crew-sync/', crew_sync, name='crew-sync'),
    path('generate-depth/', generate_depth, name='generate-depth'),
    path('generate-layouts/', GenerateLayoutsView.as_view(), name='generate-layouts'),
    path('sun-map/', sun_map_view, name='sun-map'),   # Mark your yard → Show sun & shade
    path('scan-zones/', scan_zones, name='scan-zones'),
    path('photo-objects/', photo_objects, name='photo-objects'),
    path('layout-review/', layout_review, name='layout-review'),
    path('layout-place/', layout_place, name='layout-place'),
    path('pricing/', pricing_settings, name='pricing'),
    path('pricing/estimate/', pricing_estimate, name='pricing-estimate'),
    path('pricing/suggest/', budget_suggestion, name='pricing-suggest'),
    path('pricing/quick/', quick_estimate, name='pricing-quick'),
    path('admin/overview/', business_overview, name='business-overview'),
    path('admin/activity/', activity_list, name='activity-log'),
    path('reports/money/', money_in, name='report-money'),
    path('reports/balances/', balances, name='report-balances'),
    path('reports/crew/', crew_output, name='report-crew'),
    path('reports/areas/', customer_areas, name='report-areas'),
    path('cash/', cash_overview, name='cash-overview'),
    path('cash/receive/', cash_receive, name='cash-receive'),
    path('business/', business_profile, name='business-profile'),
    path('push/config/', push.push_config, name='push-config'),
    path('push/subscribe/', push.push_subscribe, name='push-subscribe'),
    path('push/unsubscribe/', push.push_unsubscribe, name='push-unsubscribe'),
    path('push/test/', push.push_test, name='push-test'),
    path('ai-designer/health/', ai_designer_health, name='ai-designer-health'),
    path('register/', RegisterView.as_view(), name='auth_register'),
    path('checkout/', checkout, name='checkout'),
    path('cart/', my_cart, name='my_cart'),
    path('designs/<int:pk>/share/', design_share, name='design-share'),
    path('designs/<int:pk>/proposal/', design_proposal, name='design-proposal'),
    path('shared-designs/<str:token>/', shared_design, name='shared-design'),
    path('create-checkout-session/', create_checkout_session, name='create_checkout_session'),
    path('paymongo-webhook/', paymongo_webhook, name='paymongo_webhook'),
    path('order-receipt/<int:pk>/', order_receipt, name='order_receipt'),
    path('project-payments/<str:token>/', project_payment_detail, name='project_payment_detail'),
    path('project-payments/<str:token>/checkout/', project_payment_checkout, name='project_payment_checkout'),
    path('password-reset/', password_reset_request, name='password-reset'),
    path('password-reset/confirm/', password_reset_confirm, name='password-reset-confirm'),
    path('upload-design-image/', upload_design_image, name='upload_design_image'),
    path('analytics/income/', income_analytics, name='income-analytics'),
    path('funnel-events/', record_funnel_event, name='funnel-event'),
    path('funnel-events/summary/', funnel_summary, name='funnel-summary'),
    path('review-highlights/', review_highlights, name='review-highlights'),
    path('review-moderation/', review_moderation_list, name='review-moderation'),
    path('review-moderation/<str:source>/<int:pk>/', moderate_review, name='review-moderate'),
]
