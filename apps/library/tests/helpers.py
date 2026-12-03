"""Shared test helpers, constants and base classes for the apps.library test modules."""
import os
from unittest.mock import patch
from django.urls import reverse
from rest_framework.test import APITestCase
from django.contrib.auth.models import User
from rest_framework_simplejwt.tokens import RefreshToken
import io
import tempfile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from apps.library.models import InventoryItem

# A real, pinned delivery / site address (Barangay 1, Lucena City): orders and bookings require one
QUEZON_ADDRESS = {'city_code': '045624000', 'barangay_code': '045624002', 'street': '12 Quezon Ave',
                  'landmark': 'beside the chapel', 'lat': 13.9358, 'lng': 121.6129, 'source': 'pin'}


def _lawn_centre(plan):
    """The middle of a garden plan's lawn (rect or ellipse)."""
    shape, a, b, c, d = plan.lawn
    return ((a + b) / 2, (c + d) / 2) if shape == 'rect' else (a, b)


def designer_setup(self):
    """setUp of the AI Designer tests: four catalogue plants, no real Gemini, a signed-in customer, the layouts URL and a valid request. Shared by the site and layout tests."""
    from django.core.cache import cache
    from apps.library.models import InventoryItem
    cache.clear()  # throttle history, the layout cache and the Gemini breaker live here
    # Never call the real Gemini from tests (it spends the daily free quota and makes tests flaky):
    # no key unless a test sets its own fake one and mocks the client. GOOGLE_API_KEY wins over
    # GEMINI_API_KEY in garden_ai.gemini_api_key, so both are cleared.
    keys = patch.dict(os.environ, {'GOOGLE_API_KEY': '', 'GEMINI_API_KEY': ''})
    keys.start()
    self.addCleanup(keys.stop)
    self.user = User.objects.create_user(username='testuser', password='password123')
    self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {RefreshToken.for_user(self.user).access_token}')
    self.url = reverse('generate-layouts')
    InventoryItem.objects.create(id=1, name="Oak Tree", category="plant", unit_price=1000, stock_quantity=10, real_world_size=4.0)
    InventoryItem.objects.create(id=2, name="Fern", category="plant", unit_price=500, stock_quantity=20, real_world_size=1.0)
    InventoryItem.objects.create(id=3, name="Palm Tree", category="plant", unit_price=800, stock_quantity=2, real_world_size=5.0)
    InventoryItem.objects.create(id=4, name="Rose", category="plant", unit_price=200, stock_quantity=40, real_world_size=0.5)
    self.valid = {'budget': 80000, 'lot_width': 10, 'lot_length': 12, 'preferred_plant_ids': ['1', '2']}

TEMP_MEDIA = tempfile.mkdtemp(prefix='portfolio-tests-')


def _photo_with_gps(name='site.jpg'):
    """A JPEG carrying EXIF GPS data, like a phone photo."""
    from PIL import Image
    img = Image.new('RGB', (64, 48), (34, 139, 34))
    exif = Image.Exif()
    exif[0x010F] = 'PhoneMaker'                       # Make
    exif[0x8825] = {1: 'N', 2: (14.0, 35.0, 58.0), 3: 'E', 4: (120.0, 59.0, 3.0)}  # GPS IFD
    buf = io.BytesIO()
    img.save(buf, format='JPEG', exif=exif)
    return SimpleUploadedFile(name, buf.getvalue(), content_type='image/jpeg')


def datetime_date(iso):
    import datetime
    return datetime.date.fromisoformat(iso)


TEST_VAPID = dict(VAPID_PUBLIC_KEY='BPublicKeyForTests', VAPID_PRIVATE_KEY='private-key-for-tests', VAPID_SUBJECT='mailto:test@example.com')


def finish_crew_work(booking, with_after_photo=True):
    """Test helper: every crew stage done (+ an After photo), i.e. a job that may be submitted."""
    from django.core.files.base import ContentFile
    from apps.library.models import ProjectMilestone, ProjectProgressMedia, ProjectTracker
    for phase in ('site_prep', 'installation', 'final_inspection'):
        ProjectMilestone.objects.update_or_create(booking=booking, phase=phase, defaults={'completion_pct': 100})
    if with_after_photo:
        tracker, _ = ProjectTracker.objects.get_or_create(booking=booking, defaults={'total_price': 0, 'remaining_balance': 0})
        media = ProjectProgressMedia(project=tracker, construction_phase='AFTER')
        with override_settings(MEDIA_ROOT=tempfile.mkdtemp(prefix='fieldwork-photo-')):   # never the real media folder
            media.file_path.save('after.jpg', ContentFile(b'\xff\xd8\xff\xd9'), save=False)
        media.save()


class MoneyControlBase(APITestCase):
    def setUp(self):
        from apps.library.models import StaffProfile
        self.owner = User.objects.create_superuser(username='owner', password='pw', email='o@example.com')
        self.office = User.objects.create_user(username='office', password='pw', is_staff=True)
        StaffProfile.objects.create(user=self.office, role='OFFICE_ADMIN')
        self.crew = User.objects.create_user(username='crew', password='pw', is_staff=True, first_name='Eddie')
        StaffProfile.objects.create(user=self.crew, role='FIELD_CREW')
        self.customer = User.objects.create_user(username='cust', password='pw')

    def _as(self, user):
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {RefreshToken.for_user(user).access_token}')

    def _order(self, total, method='cod', delivered_by=None, **extra):
        from django.utils import timezone
        from apps.library.models import Order
        return Order.objects.create(user=self.customer, customer_name='Ana', customer_email='a@x.com', total_price=total,
                                    payment_method=method, status='Delivered', payment_status='Paid',
                                    delivered_by=delivered_by, delivered_at=timezone.now(), **extra)


def _glb(gltf=None, total_pad=0):
    """A minimal binary glTF: header + JSON chunk (+ optional padding bytes in a BIN chunk)."""
    import json as _json
    import struct as _struct
    body = _json.dumps(gltf if gltf is not None else
                       {'asset': {'version': '2.0'}, 'meshes': [{'primitives': []}]}).encode()
    body += b' ' * (-len(body) % 4)
    chunks = _struct.pack('<II', len(body), 0x4E4F534A) + body
    if total_pad:
        chunks += _struct.pack('<II', total_pad, 0x004E4942) + b'\0' * total_pad
    return b'glTF' + _struct.pack('<II', 2, 12 + len(chunks)) + chunks


R2_TEST = dict(R2_ENABLED=True, R2_ACCOUNT_ID='acc123', R2_ACCESS_KEY_ID='AKID', R2_SECRET_ACCESS_KEY='secret',
               R2_BUCKET='models-bucket', R2_PUBLIC_URL='https://pub-test.r2.dev')


def _jpeg_bytes():
    import io as _io
    from PIL import Image as _Image
    buf = _io.BytesIO()
    _Image.new('RGB', (8, 8), (40, 160, 90)).save(buf, format='JPEG')
    return buf.getvalue()
