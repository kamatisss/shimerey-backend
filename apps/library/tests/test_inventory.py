"""Inventory: items, stock changes, 3D models and photos, and job materials."""
from unittest.mock import patch, MagicMock
from django.urls import reverse
from rest_framework.test import APITestCase
from django.contrib.auth.models import User
from rest_framework_simplejwt.tokens import RefreshToken
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from apps.library.models import InventoryItem, UploadedModel
from .helpers import MoneyControlBase, QUEZON_ADDRESS, R2_TEST, TEMP_MEDIA, _glb, _jpeg_bytes, _photo_with_gps


class InventoryUploadTests(APITestCase):
    """Product photos uploaded from the Inventory page; 3D models are picked from the bundled catalog by name."""

    def setUp(self):
        from apps.library.models import InventoryItem, StaffProfile
        self.office = User.objects.create_user(username='office', password='pw', is_staff=True)
        StaffProfile.objects.create(user=self.office, role='OFFICE_ADMIN')
        self.customer = User.objects.create_user(username='cust', password='pw')
        self.item = InventoryItem.objects.create(name='Fern', category='plant', unit_price=500, stock_quantity=10)
        self.url = f'/api/inventory/{self.item.id}/'

    def _as(self, user):
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {RefreshToken.for_user(user).access_token}')

    def test_photo_is_saved_and_model_is_picked_by_name(self):
        from PIL import Image
        self._as(self.office)
        r = self.client.patch(self.url, {'thumbnail': _photo_with_gps('fern.jpg'), 'model_file': 'Geranium.glb'}, format='multipart')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertTrue(r.data['thumbnail'].startswith('http://testserver/media/thumbnails/'))
        self.assertEqual(r.data['model_file'], 'geranium.glb')                 # a bundled model's name
        self.item.refresh_from_db()
        with Image.open(self.item.thumbnail.path) as img:
            self.assertEqual(img.format, 'JPEG')
            self.assertNotIn(0x8825, img.getexif())  # phone GPS stripped
        # An edit keeps the photo and model, and can no longer overwrite stock
        r = self.client.patch(self.url, {'stock_quantity': 4, 'name': 'Fern'}, format='multipart')
        self.item.refresh_from_db()
        self.assertTrue(self.item.thumbnail and self.item.model_file)
        self.assertEqual(self.item.stock_quantity, 10)

    def test_growth_heights_are_checked(self):
        self._as(self.office)
        self.item.real_world_size = 3.5
        self.item.save()
        ok = self.client.patch(self.url, {'planting_height': '1.2', 'mature_height': '4'}, format='multipart')
        self.assertEqual(ok.status_code, 200, ok.data)
        self.assertEqual((ok.data['planting_height'], ok.data['mature_height']), (1.2, 4.0))
        # Empty = unknown
        cleared = self.client.patch(self.url, {'planting_height': ''}, format='multipart')
        self.assertEqual(cleared.status_code, 200, cleared.data)
        self.assertIsNone(cleared.data['planting_height'])
        # At planting can't be taller than at 2 years; fully grown can't be shorter
        bad = self.client.patch(self.url, {'planting_height': 5, 'mature_height': 2}, format='json')
        self.assertEqual(bad.status_code, 400)
        self.assertEqual(set(bad.data), {'planting_height', 'mature_height'})
        self.assertEqual(self.client.patch(self.url, {'mature_height': 99}, format='json').status_code, 400)
        # Not a plant: growth heights don't apply
        r = self.client.patch(self.url, {'category': 'furniture', 'mature_height': 6}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertIsNone(r.data['mature_height'])

    def test_specimen_size_is_checked(self):
        """Specimen price and planted height: both or neither, dearer than standard, between planting and grown."""
        self._as(self.office)
        self.item.planting_height, self.item.real_world_size, self.item.mature_height = 0.4, 1.0, 2.0
        self.item.save()
        patch = lambda data: self.client.patch(self.url, data, format='json')  # noqa: E731
        ok = patch({'specimen_price': '1200', 'specimen_height': 1.2})
        self.assertEqual(ok.status_code, 200, ok.data)
        self.assertEqual((float(ok.data['specimen_price']), ok.data['specimen_height']), (1200.0, 1.2))
        self.assertIn('specimen_price', patch({'specimen_price': '400', 'specimen_height': 1.2}).data)    # cheaper than ₱500
        self.assertIn('specimen_height', patch({'specimen_price': '900', 'specimen_height': 0.3}).data)   # not bigger
        self.assertIn('specimen_height', patch({'specimen_price': '900', 'specimen_height': 2.5}).data)   # past grown
        self.assertIn('specimen_height', patch({'specimen_price': '900', 'specimen_height': None}).data)  # price alone
        cleared = patch({'specimen_price': None, 'specimen_height': None})
        self.assertEqual(cleared.status_code, 200, cleared.data)
        self.assertIsNone(cleared.data['specimen_price'])
        r = patch({'category': 'furniture', 'specimen_price': '900', 'specimen_height': 1.2})
        self.assertEqual(r.status_code, 200, r.data)
        self.assertIsNone(r.data['specimen_price'])

    def test_years_to_mature_is_checked(self):
        """Years after planting until fully grown (the 3D "Fully grown" card): 1–60, empty = unknown, plants only."""
        self._as(self.office)
        ok = self.client.patch(self.url, {'years_to_mature': '12'}, format='multipart')
        self.assertEqual(ok.status_code, 200, ok.data)
        self.assertEqual(ok.data['years_to_mature'], 12)
        cleared = self.client.patch(self.url, {'years_to_mature': ''}, format='multipart')
        self.assertEqual(cleared.status_code, 200, cleared.data)
        self.assertIsNone(cleared.data['years_to_mature'])
        self.assertEqual(self.client.patch(self.url, {'years_to_mature': 0}, format='json').status_code, 400)
        self.assertEqual(self.client.patch(self.url, {'years_to_mature': 61}, format='json').status_code, 400)
        r = self.client.patch(self.url, {'category': 'furniture', 'years_to_mature': 5}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertIsNone(r.data['years_to_mature'])

    def test_growth_spreads_are_checked(self):
        """Widths at planting / ~2 years / fully grown (the 3D growth view widens plants at their own pace)."""
        self._as(self.office)
        ok = self.client.patch(self.url, {'planting_spread': '0.6', 'established_spread': '1.5', 'mature_spread': '3'},
                               format='multipart')
        self.assertEqual(ok.status_code, 200, ok.data)
        self.assertEqual((ok.data['planting_spread'], ok.data['established_spread'], ok.data['mature_spread']), (0.6, 1.5, 3.0))
        # Must read small ≤ medium ≤ large
        bad = self.client.patch(self.url, {'planting_spread': 2, 'mature_spread': 1}, format='json')
        self.assertEqual(bad.status_code, 400)
        self.assertEqual(set(bad.data), {'planting_spread', 'mature_spread'})
        self.assertEqual(self.client.patch(self.url, {'mature_spread': 99}, format='json').status_code, 400)
        # The 3D view grows from the 2-year width, so the others need it
        r = self.client.patch(self.url, {'established_spread': ''}, format='multipart')
        self.assertEqual(r.status_code, 400)
        self.assertIn('established_spread', r.data)
        cleared = self.client.patch(self.url, {'planting_spread': '', 'established_spread': '', 'mature_spread': ''}, format='multipart')
        self.assertEqual(cleared.status_code, 200, cleared.data)
        self.assertIsNone(cleared.data['established_spread'])
        # Not a plant: widths don't apply
        r = self.client.patch(self.url, {'category': 'hardscape', 'established_spread': 2}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertIsNone(r.data['established_spread'])

    def test_bad_models_and_files_are_rejected(self):
        self._as(self.office)
        glb = SimpleUploadedFile('rock.glb', b'glTF' + b'\x00' * 32, content_type='model/gltf-binary')
        self.assertEqual(self.client.patch(self.url, {'model_file': glb}, format='multipart').status_code, 400)   # no uploads any more
        for bad in ('../../etc/passwd', 'rock.exe', 'https://evil.example/x.glb'):
            self.assertEqual(self.client.patch(self.url, {'model_file': bad}, format='json').status_code, 400, bad)
        self.assertEqual(self.client.patch(self.url, {'model_file': ''}, format='json').status_code, 200)       # no 3D model
        notimg = SimpleUploadedFile('x.jpg', b'hello', content_type='image/jpeg')
        self.assertEqual(self.client.patch(self.url, {'thumbnail': notimg}, format='multipart').status_code, 400)

    def test_customers_cannot_upload(self):
        self._as(self.customer)
        self.assertEqual(self.client.patch(self.url, {'thumbnail': _photo_with_gps()}, format='multipart').status_code, 403)


class InventoryStockTests(APITestCase):
    """Stock moves only through recorded adjustments; archived items leave the shop but keep their history."""

    def setUp(self):
        from apps.library.models import InventoryItem, StaffProfile
        self.office = User.objects.create_user(username='office', password='pw', is_staff=True)
        StaffProfile.objects.create(user=self.office, role='OFFICE_ADMIN')
        self.customer = User.objects.create_user(username='cust', password='pw')
        self.item = InventoryItem.objects.create(name='Fern', category='plant', unit_price=100, stock_quantity=10, reorder_level=5)

    def _as(self, user):
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {RefreshToken.for_user(user).access_token}')

    def _adjust(self, reason, quantity, note=''):
        return self.client.post(f'/api/inventory/{self.item.id}/adjust_stock/', {'reason': reason, 'quantity': quantity, 'note': note}, format='json')

    def test_restock_damage_and_count_are_recorded(self):
        self._as(self.office)
        r = self._adjust('restock', 6, 'Supplier delivery')
        self.assertEqual((r.status_code, r.data['item']['stock_quantity'], r.data['movement']['change']), (200, 16, 6))
        self.assertIn('more than', self._adjust('damaged', 99).data['error'].replace('at most', 'more than'))
        self.assertEqual(self._adjust('damaged', 4, 'Dead in transit').data['item']['stock_quantity'], 12)
        r = self._adjust('count', 3)
        self.assertEqual((r.data['movement']['change'], r.data['item']['stock_quantity'], r.data['item']['is_low_stock']), (-9, 3, True))
        self.assertIn('Nothing to change', self._adjust('count', 3).data['error'])
        self.assertEqual(self._adjust('sale', 1).status_code, 400)                    # orders record sales themselves
        history = self.client.get(f'/api/inventory/{self.item.id}/stock_history/').data
        self.assertEqual([(h['reason'], h['change'], h['quantity_after']) for h in history],
                         [('count', -9, 3), ('damaged', -4, 12), ('restock', 6, 16)])
        self.assertEqual(history[1]['note'], 'Dead in transit')

    def test_orders_record_sales_and_returns(self):
        from apps.library.models import Order, StockMovement
        self._as(self.customer)
        r = self.client.post('/api/checkout/', {
            'customer_name': 'Cust', 'customer_email': 'c@example.com', 'address': QUEZON_ADDRESS,
            'customer_phone': '09171234567', 'payment_method': 'cod', 'items': [{'id': self.item.id, 'quantity': 3}]}, format='json')
        self.assertEqual(r.status_code, 201, r.data)
        sale = StockMovement.objects.get(item=self.item, reason='sale')
        self.assertEqual((sale.change, sale.quantity_after, sale.note), (-3, 7, f"Order #{r.data['order_id']}"))
        self._as(self.office)
        self.client.patch(f"/api/orders/{r.data['order_id']}/update_status/", {'status': 'Cancelled'}, format='json')
        back = StockMovement.objects.get(item=self.item, reason='released')
        self.assertEqual((back.change, back.quantity_after), (3, 10))
        self.assertEqual(Order.objects.get(pk=r.data['order_id']).status, 'Cancelled')

    def test_the_office_hears_when_stock_runs_low_or_out(self):
        from apps.library.models import Notification
        bell = lambda kind: list(Notification.objects.filter(user=self.office, kind=kind).values_list('count', 'message', 'link'))   # noqa: E731
        self._as(self.office)
        self._adjust('damaged', 4)                                    # 10 → 6: still above its alert level (5)
        self.assertEqual(bell('stock_low'), [])
        self._as(self.customer)                                       # a sale takes it to 5: the alert
        r = self.client.post('/api/checkout/', {
            'customer_name': 'Cust', 'customer_email': 'c@example.com', 'address': QUEZON_ADDRESS,
            'customer_phone': '09171234567', 'payment_method': 'cod', 'items': [{'id': self.item.id, 'quantity': 1}]}, format='json')
        self.assertEqual(r.status_code, 201, r.data)
        [(count, message, link)] = bell('stock_low')
        self.assertEqual((count, link), (1, '/inventory?stock=low'))
        self.assertIn('Fern is low on stock: 5 left (your alert level is 5)', message)
        self.assertFalse(Notification.objects.filter(user=self.customer, kind__startswith='stock').exists())   # office only
        self._as(self.office)
        self._adjust('damaged', 1)                                    # 5 → 4: already low, no second alert
        self.assertEqual([c for c, _, _ in bell('stock_low')], [1])
        # Only the unit held for the order above is left on the shelf: 0 for sale, out of stock
        self._adjust('count', 1)
        [(count, message, link)] = bell('stock_out')
        self.assertEqual((count, link), (1, '/inventory?stock=out'))
        self.assertIn('Fern is out of stock', message)
        self._adjust('restock', 20)                                   # back up: a later drop alerts again
        self._adjust('count', 3)
        self.assertEqual([c for c, _, _ in bell('stock_low')], [2])   # grouped with the unread one: "2 items are low"
        self.assertIn('2 items are low on stock', bell('stock_low')[0][1])

    def test_archive_instead_of_delete(self):
        from apps.library.models import InventoryItem
        self._as(self.office)
        self.assertEqual(self.client.delete(f'/api/inventory/{self.item.id}/').status_code, 200)
        self.assertFalse(InventoryItem.objects.get(pk=self.item.id).is_active)      # still there
        self.client.credentials()
        self.assertEqual(self.client.get('/api/inventory/').data, [])               # gone from the shop / Studio
        self._as(self.customer)
        r = self.client.post('/api/checkout/', {
            'customer_name': 'Cust', 'customer_email': 'c@example.com', 'address': QUEZON_ADDRESS,
            'customer_phone': '09171234567', 'payment_method': 'cod', 'items': [{'id': self.item.id, 'quantity': 1}]}, format='json')
        self.assertIn('no longer sold', r.data['error'])
        self._as(self.office)
        self.assertEqual(len(self.client.get('/api/inventory/?archived=1').data), 1)
        self.client.post(f'/api/inventory/{self.item.id}/restore/')
        self.assertTrue(InventoryItem.objects.get(pk=self.item.id).is_active)

    def test_customers_cannot_change_stock(self):
        self._as(self.customer)
        self.assertEqual(self._adjust('restock', 5).status_code, 403)
        self.assertEqual(self.client.get('/api/inventory/?archived=1').status_code, 200)   # just the public list
        self.assertEqual(self.client.get(f'/api/inventory/{self.item.id}/usage/').status_code, 403)

    def test_usage_for_the_confirm_dialogs(self):
        from apps.library.models import GardenDesign, InventoryItem, Order, OrderItem
        other = InventoryItem.objects.create(name='Palm', category='plant', unit_price=900, stock_quantity=1)
        self._as(self.office)
        r = self.client.get(f'/api/inventory/{other.id}/usage/')
        self.assertEqual((r.status_code, r.data['in_use'], r.data['designs']), (200, False, 0))   # never used: deletable later

        for status_ in ('Paid', 'Delivered', 'Cancelled'):
            o = Order.objects.create(user=self.customer, customer_name='Ana', customer_email='a@x.com', total_price=100, status=status_)
            OrderItem.objects.create(order=o, item=self.item, quantity=1, price_at_booking=100)
        # An AI layout and a Studio design place it; a third design only has an id that contains its digits
        GardenDesign.objects.create(user=self.customer, placed_items=[{'plant_id': str(self.item.id), 'x': 1, 'z': 1}])
        GardenDesign.objects.create(user=self.customer, placed_items=[{'productId': self.item.id, 'position': {'x': 0}}])
        GardenDesign.objects.create(user=self.customer, placed_items=[{'plant_id': f'{self.item.id}0'}])
        r = self.client.get(f'/api/inventory/{self.item.id}/usage/')
        self.assertEqual((r.data['orders'], r.data['designs'], r.data['in_use']), ({'total': 3, 'open': 1}, 2, True))
        self.assertEqual(r.data['stock'], {'quantity': 10, 'value': 1000.0})

    def test_archive_reason_goes_into_the_activity_log(self):
        from apps.library.models import ActivityLog
        self._as(self.office)
        self.client.delete(f'/api/inventory/{self.item.id}/', {'reason': '  Supplier  stopped it '}, format='json')
        entry = ActivityLog.objects.get(action='item_archived')
        self.assertEqual((entry.summary, entry.details['reason']), ('Took Fern off sale (archived) — reason: Supplier stopped it', 'Supplier stopped it'))


class PermanentDeleteTests(APITestCase):
    """Inventory → Archived → Delete permanently: owner only, archived only, never while anything uses the item."""

    def setUp(self):
        from apps.library.models import InventoryItem, StaffProfile
        self.owner = User.objects.create_superuser(username='owner', password='pw', email='o@example.com')
        self.office = User.objects.create_user(username='office', password='pw', is_staff=True)
        StaffProfile.objects.create(user=self.office, role='OFFICE_ADMIN')
        self.customer = User.objects.create_user(username='cust', password='pw')
        self.item = InventoryItem.objects.create(name='Test  Fern', category='plant', unit_price=100, stock_quantity=4, is_active=False)

    def _as(self, user):
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {RefreshToken.for_user(user).access_token}')

    def _delete(self, name='Test Fern'):
        return self.client.post(f'/api/inventory/{self.item.id}/delete_permanently/', {'confirm_name': name}, format='json')

    def test_owner_only_archived_only_exact_name(self):
        from apps.library.models import InventoryItem
        self._as(self.office)
        self.assertEqual(self._delete().status_code, 403)
        self._as(self.owner)
        self.assertEqual(self._delete('test fern').status_code, 400)                     # the name, exactly
        InventoryItem.objects.filter(pk=self.item.pk).update(is_active=True)
        r = self._delete()
        self.assertEqual(r.status_code, 400)
        self.assertIn('Archive the item first', r.data['error'])
        self.assertTrue(InventoryItem.objects.filter(pk=self.item.pk).exists())

    def test_blocked_while_anything_uses_it(self):
        import datetime
        from apps.library.models import DesignReview, GardenDesign, InventoryItem, Order, OrderItem, ServiceBooking
        self._as(self.owner)
        cases = []
        o = Order.objects.create(user=self.customer, customer_name='Ana', customer_email='a@x.com', total_price=100, status='Delivered')
        line = OrderItem.objects.create(order=o, item=self.item, quantity=1, price_at_booking=100)
        cases.append(('an order', lambda: line.delete()))
        d1 = GardenDesign.objects.create(user=self.customer, placed_items=[{'productId': self.item.id}])
        cases.append(('placed in a design', lambda: d1.delete()))
        d2 = GardenDesign.objects.create(user=self.customer, plant_breakdown=[{'plant_id': str(self.item.id), 'quantity': 2}])
        cases.append(('a design plant list', lambda: d2.delete()))
        booking = ServiceBooking.objects.create(user=self.customer, service_type='maintenance', scheduled_date=datetime.date.today())
        rev = DesignReview.objects.create(booking=booking, revision=1, kind='sent',
                                          snapshot={'design': {'placed_items': [{'plant_id': self.item.id}]}})
        cases.append(('a reviewed design version', lambda: rev.delete()))
        for what, undo in cases:
            r = self._delete()
            self.assertEqual(r.status_code, 409, what)
            self.assertTrue(r.data['usage']['in_use'], what)
            undo()
        self.assertTrue(InventoryItem.objects.filter(pk=self.item.pk).exists())

    def test_delete_removes_it_and_keeps_a_record(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        from apps.library import inventory
        from apps.library.models import ActivityLog, InventoryItem, SavedCart, StockMovement
        inventory.record(self.item, 4, 'opening', user=self.owner, note='New item')
        self.item.thumbnail = SimpleUploadedFile('fern.jpg', b'\xff\xd8\xff\xe0picture', content_type='image/jpeg')
        self.item.save()
        picture = self.item.thumbnail.name
        storage = self.item.thumbnail.storage
        self.assertTrue(storage.exists(picture))
        other = InventoryItem.objects.create(name='Palm', category='plant', unit_price=900)
        SavedCart.objects.create(user=self.customer, items=[{'id': self.item.id, 'quantity': 2}, {'id': other.id, 'quantity': 1}])

        self._as(self.owner)
        with self.captureOnCommitCallbacks(execute=True):
            r = self._delete('  Test Fern ')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertFalse(InventoryItem.objects.filter(pk=self.item.pk).exists())
        self.assertFalse(StockMovement.objects.filter(item_id=self.item.pk).exists())
        self.assertFalse(storage.exists(picture))
        self.assertEqual(SavedCart.objects.get(user=self.customer).items, [{'id': other.id, 'quantity': 1}])
        entry = ActivityLog.objects.get(action='item_deleted')
        self.assertEqual((entry.actor, entry.details['name'], entry.details['unit_price'], entry.details['stock_moves']),
                         (self.owner, 'Test  Fern', '100.00', 1))

    def test_archived_info_says_when_who_and_why(self):
        from apps.library.models import InventoryItem
        InventoryItem.objects.filter(pk=self.item.pk).update(is_active=True)
        self._as(self.office)
        self.client.delete(f'/api/inventory/{self.item.id}/', {'reason': 'Old reason'}, format='json')
        self.client.post(f'/api/inventory/{self.item.id}/restore/')
        self.client.delete(f'/api/inventory/{self.item.id}/', {'reason': 'Supplier stopped it'}, format='json')
        info = self.client.get('/api/inventory/archived_info/').data[str(self.item.id)]
        self.assertEqual((info['by'], info['reason']), ('office', 'Supplier stopped it'))


class ModelSizeTests(MoneyControlBase):
    """real_world_size: metres at established size (height for plants/furniture, longest side for hardscape)."""

    def test_size_is_editable_and_checked(self):
        from apps.library.models import InventoryItem
        item = InventoryItem.objects.create(name='Heliconia', category='plant', unit_price=400, stock_quantity=5)
        self._as(self.office)
        url = f'/api/inventory/{item.id}/'
        self.assertEqual(self.client.patch(url, {'real_world_size': 0}, format='json').status_code, 400)
        self.assertEqual(self.client.patch(url, {'real_world_size': 80}, format='json').status_code, 400)
        r = self.client.patch(url, {'real_world_size': '1.8'}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        item.refresh_from_db()
        self.assertEqual(item.real_world_size, 1.8)
        # The backend reads it as plant height: 1.8 m is a mid-layer plant
        from apps.library.pricing import layer_of
        self.assertEqual(layer_of(item), 'mid')


class InventorySpacingTests(APITestCase):
    """Planting distance (spacing_cm) from the Inventory form: optional, 10–400 cm."""

    def setUp(self):
        from apps.library.models import InventoryItem, StaffProfile
        self.office = User.objects.create_user(username='spoffice', password='pw', is_staff=True)
        StaffProfile.objects.create(user=self.office, role='OFFICE_ADMIN')
        self.item = InventoryItem.objects.create(name='Fern', category='plant', unit_price=150, stock_quantity=3)
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {RefreshToken.for_user(self.office).access_token}')
        self.url = f'/api/inventory/{self.item.id}/'

    def test_set_clear_and_reject_out_of_range(self):
        self.assertEqual(self.client.patch(self.url, {'spacing_cm': '90'}, format='multipart').status_code, 200)
        self.item.refresh_from_db()
        self.assertEqual(self.item.spacing_cm, 90)
        self.assertEqual(self.client.patch(self.url, {'spacing_cm': ''}, format='multipart').status_code, 200)
        self.item.refresh_from_db()
        self.assertIsNone(self.item.spacing_cm)
        r = self.client.patch(self.url, {'spacing_cm': '5000'}, format='multipart')
        self.assertEqual(r.status_code, 400)
        self.assertIn('spacing_cm', r.data)


# Server-disk mode, whatever R2 keys the developer's .env holds
@override_settings(MEDIA_ROOT=TEMP_MEDIA, R2_ENABLED=False, MAX_MODEL_UPLOAD_BYTES=5 * 1024 * 1024,
                   MAX_TOTAL_MODEL_BYTES=150 * 1024 * 1024)
class ModelUploadTests(APITestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser(username='modeladmin', password='password123')
        self.customer = User.objects.create_user(username='modelcustomer', password='password123')

    def upload(self, data, name='Fern.glb', label='Boston Fern', category='plant'):
        from django.core.files.uploadedfile import SimpleUploadedFile
        return self.client.post('/api/inventory-models/', {
            'file': SimpleUploadedFile(name, data, content_type='model/gltf-binary'),
            'label': label, 'category': category}, format='multipart')

    def test_office_uploads_and_file_is_served_with_cors(self):
        self.client.force_authenticate(self.admin)
        res = self.upload(_glb(total_pad=64))
        self.assertEqual(res.status_code, 201, res.data)
        name = res.data['file_name']
        self.assertRegex(name, r'^boston-fern-[0-9a-f]{6}\.glb$')
        self.client.force_authenticate(None)
        got = self.client.get(f'/api/model-files/{name}', HTTP_ORIGIN='https://example.vercel.app')
        self.assertEqual(got.status_code, 200)
        self.assertEqual(b''.join(got.streaming_content)[:4], b'glTF')
        self.assertEqual(got['Content-Type'], 'model/gltf-binary')
        self.assertIn('access-control-allow-origin', {k.lower() for k in got.headers})

    def test_item_can_use_uploaded_model_and_blocks_its_delete(self):
        self.client.force_authenticate(self.admin)
        res = self.upload(_glb())
        name, pk = res.data['file_name'], res.data['id']
        InventoryItem.objects.create(name='Fern', category='plant', unit_price=100, model_file=name)
        self.assertEqual(self.client.delete(f'/api/inventory-models/{pk}/').status_code, 409)
        InventoryItem.objects.filter(model_file=name).update(model_file='')
        self.assertEqual(self.client.delete(f'/api/inventory-models/{pk}/').status_code, 204)
        self.assertEqual(self.client.get(f'/api/model-files/{name}').status_code, 404)

    def test_rejects_non_glb_and_unsupported_models(self):
        self.client.force_authenticate(self.admin)
        self.assertIn('not a .glb', self.upload(b'PK\x03\x04' + b'\0' * 40).data['file'])
        self.assertIn('separate files', self.upload(_glb({'asset': {'version': '2.0'}, 'meshes': [{}],
                                                          'images': [{'uri': 'leaf.png'}]})).data['file'])
        self.assertIn('Draco', self.upload(_glb({'asset': {'version': '2.0'}, 'meshes': [{}],
                                                 'extensionsRequired': ['KHR_draco_mesh_compression']})).data['file'])
        self.assertIn('no 3D shapes', self.upload(_glb({'asset': {'version': '2.0'}})).data['file'])
        self.assertEqual(self.upload(b'glTF' + b'\0' * 40, name='a.txt').status_code, 400)
        self.assertEqual(UploadedModel.objects.count(), 0)

    def test_size_limits(self):
        self.client.force_authenticate(self.admin)
        with self.settings(MAX_MODEL_UPLOAD_BYTES=100):
            self.assertIn('the limit is', self.upload(_glb(total_pad=200)).data['file'])
        with self.settings(MAX_TOTAL_MODEL_BYTES=100):
            self.assertIn('Not enough space', self.upload(_glb(total_pad=200)).data['file'])

    def test_customers_cannot_upload_or_list(self):
        self.client.force_authenticate(self.customer)
        self.assertEqual(self.upload(_glb()).status_code, 403)
        self.assertEqual(self.client.get('/api/inventory-models/').status_code, 403)
        self.client.force_authenticate(None)
        self.assertEqual(self.client.get('/api/model-files/../../db.sqlite3').status_code, 404)


class R2SignerTests(APITestCase):
    def test_matches_aws_reference_signature(self):
        # AWS's published SigV4 query-string example (S3 docs: "Authenticating Requests: Using Query Parameters")
        from datetime import datetime, timezone
        from apps.library.r2 import presign_url
        url = presign_url('GET', 'examplebucket.s3.amazonaws.com', '/test.txt', 'AKIAIOSFODNN7EXAMPLE',
                          'wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY', region='us-east-1', expires=86400,
                          now=datetime(2013, 5, 24, tzinfo=timezone.utc))
        self.assertTrue(url.endswith('X-Amz-Signature=aeeed9bbccd4d02ee5c0109b86d86835f995330da4c265957d157751f604d404'))


@override_settings(MEDIA_ROOT=TEMP_MEDIA, **R2_TEST)
class R2ModelUploadTests(APITestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser(username='r2admin', password='password123')
        self.client.force_authenticate(self.admin)

    def start(self, size=1000, label='Areca Palm'):
        return self.client.post('/api/inventory-models/upload-url/',
                                {'label': label, 'category': 'plant', 'size': size, 'file_name': 'areca.glb'}, format='json')

    def fake_get(self, body, code=200):
        res = MagicMock(status_code=code, content=body, text='')
        return patch('apps.library.model_uploads.requests.get', return_value=res)

    def test_direct_upload_flow(self):
        self.assertEqual(self.client.get('/api/inventory-models/').data['storage'], 'r2')
        start = self.start(size=len(_glb()))
        self.assertEqual(start.status_code, 200, start.data)
        self.assertTrue(start.data['upload_url'].startswith('https://acc123.r2.cloudflarestorage.com/models-bucket/models/areca-palm-'))
        self.assertIn('X-Amz-Signature=', start.data['upload_url'])
        with self.fake_get(_glb()):
            done = self.client.post('/api/inventory-models/confirm/', {'token': start.data['token']}, format='json')
        self.assertEqual(done.status_code, 201, done.data)
        self.assertEqual(done.data['storage'], 'r2')
        name = done.data['file_name']
        self.client.force_authenticate(None)
        got = self.client.get(f'/api/model-files/{name}', HTTP_ORIGIN='https://example.vercel.app')
        self.assertEqual(got.status_code, 302)
        self.assertEqual(got['Location'], f'https://pub-test.r2.dev/models/{name}')
        self.assertIn('access-control-allow-origin', {k.lower() for k in got.headers})

    def test_bad_file_in_r2_is_deleted_and_refused(self):
        start = self.start(size=40)
        with self.fake_get(b'PK' + bytes(38)), patch('apps.library.model_uploads.requests.delete') as delete:
            done = self.client.post('/api/inventory-models/confirm/', {'token': start.data['token']}, format='json')
        self.assertEqual(done.status_code, 400)
        self.assertIn('not a .glb', done.data['file'])
        delete.assert_called_once()
        self.assertEqual(UploadedModel.objects.count(), 0)

    def test_unreachable_r2_trusts_browser_checks(self):
        import requests as _requests
        start = self.start(size=1234)
        with patch('apps.library.model_uploads.requests.get', side_effect=_requests.ConnectionError('proxy')):
            done = self.client.post('/api/inventory-models/confirm/', {'token': start.data['token']}, format='json')
        self.assertEqual(done.status_code, 201)
        self.assertEqual(done.data['size_bytes'], 1234)

    def test_missing_upload_and_forged_token(self):
        start = self.start()
        with self.fake_get(b'', code=404):
            self.assertIn('didn’t arrive', self.client.post('/api/inventory-models/confirm/',
                                                            {'token': start.data['token']}, format='json').data['file'])
        self.assertEqual(self.client.post('/api/inventory-models/confirm/', {'token': 'x:y:z'}, format='json').status_code, 400)

    def test_limits_and_server_upload_blocked(self):
        with self.settings(MAX_MODEL_UPLOAD_BYTES=500):
            self.assertIn('the limit is', self.start(size=600).data['file'])
        from django.core.files.uploadedfile import SimpleUploadedFile
        res = self.client.post('/api/inventory-models/', {'file': SimpleUploadedFile('a.glb', _glb()), 'label': 'A'}, format='multipart')
        self.assertEqual(res.status_code, 400)

    def test_delete_removes_from_r2(self):
        m = UploadedModel.objects.create(label='Old', category='plant', file_name='old-abc123.glb', size_bytes=10, storage='r2')
        with patch('apps.library.model_uploads.requests.delete', return_value=MagicMock(status_code=204)) as delete:
            self.assertEqual(self.client.delete(f'/api/inventory-models/{m.id}/').status_code, 204)
        self.assertIn('/models-bucket/models/old-abc123.glb?', delete.call_args[0][0])


@override_settings(MEDIA_ROOT=TEMP_MEDIA)
class FileCheckTests(APITestCase):
    """Uploads are judged by their bytes, never by file name or the type the browser claims."""

    def setUp(self):
        from django.utils import timezone
        from apps.library.models import ServiceBooking, StaffProfile
        self.crew = User.objects.create_user(username='fc-crew', password='pw', is_staff=True)
        StaffProfile.objects.create(user=self.crew, role='FIELD_CREW')
        self.admin = User.objects.create_superuser(username='fc-admin', password='pw')
        customer = User.objects.create_user(username='fc-cust', password='pw')
        self.booking = ServiceBooking.objects.create(user=customer, service_type='Softscape',
                                                     scheduled_date=timezone.localdate(), status='Preparing')
        self.booking.assigned_crew.add(self.crew)

    def clock_in(self, photo):
        self.client.force_authenticate(self.crew)
        return self.client.post('/api/attendance/clock_in/', {'booking_id': self.booking.id, 'photo': photo}, format='json')

    def test_attendance_photo_cannot_smuggle_html(self):
        import base64 as _b64
        from apps.library.models import Attendance
        page = _b64.b64encode(b'<script>alert(1)</script>').decode()
        res = self.clock_in(f'data:image/html;base64,{page}')
        self.assertEqual(res.status_code, 400)
        self.assertIn('isn’t a photo', res.data['error'])
        self.assertFalse(Attendance.objects.exists())   # a refused photo leaves no half clock-in behind

    def test_attendance_photo_saved_as_clean_jpeg(self):
        import base64 as _b64
        from apps.library.models import Attendance
        res = self.clock_in('data:image/png;base64,' + _b64.b64encode(_jpeg_bytes()).decode())
        self.assertEqual(res.status_code, 201, res.data)
        self.assertTrue(Attendance.objects.get().clock_in_photo_url.name.endswith('.jpg'))

    def test_garden_photo_endpoints_refuse_renamed_files(self):
        self.client.force_authenticate(self.admin)
        fake = SimpleUploadedFile('yard.jpg', b'%PDF-1.4 not a photo', content_type='image/jpeg')
        res = self.client.post('/api/generate-depth/', {'image': fake}, format='multipart')
        self.assertEqual(res.status_code, 400)
        self.assertIn('PDF', res.json()['error'])
        heic = SimpleUploadedFile('yard.jpg', b'\x00\x00\x00\x18ftypheic' + b'\x00' * 40, content_type='image/jpeg')
        res = self.client.post('/api/scan-zones/', {'image': heic}, format='multipart')
        self.assertEqual(res.status_code, 400)
        self.assertIn('HEIC', res.data['error'])

    def test_credentials_checked_by_content(self):
        self.client.force_authenticate(self.admin)
        url = '/api/business-credentials/'
        for name, body, ok in (('permit.pdf', b'MZ\x90\x00 exe renamed', False),
                               ('permit.pdf', _jpeg_bytes(), False),
                               ('permit.jpg', _jpeg_bytes(), True),
                               ('permit.pdf', b'%PDF-1.7 real', True)):
            res = self.client.post(url, {'title': 'Permit', 'kind': 'registration',
                                         'document': SimpleUploadedFile(name, body)}, format='multipart')
            self.assertEqual(res.status_code == 201, ok, (name, res.data))

    def test_product_photo_explains_heic(self):
        self.client.force_authenticate(self.admin)
        heic = SimpleUploadedFile('fern.jpg', b'\x00\x00\x00\x18ftypheic' + b'\x00' * 40, content_type='image/jpeg')
        res = self.client.post('/api/inventory/', {'name': 'Fern', 'category': 'plant', 'unit_price': '100',
                                                   'thumbnail': heic}, format='multipart')
        self.assertEqual(res.status_code, 400)
        self.assertIn('HEIC', str(res.data['thumbnail']))


class PlantLooksTests(APITestCase):
    """Looks (flower colour, leaf colour, shape, design role): the AI Designer combines plants for a pleasing design.
    One flower-colour family per design, contrasting shapes side by side, each plant in its job; soft preferences
    that never drop the customer's own picks and change nothing for plants with no looks set."""

    def _specs(self):
        from apps.library import layout_engine as E
        S = lambda i, n, p, h, m, **kw: E.PlantSpec(i, n, p, 200, h, E.spacing_for(m), mature=m, **kw)
        return [
            S('fan', 'Fan palm', 900, 2.0, 6.0, flower='none', form='palm', role='specimen'),
            S('bamboo', 'Bamboo', 1200, 5.0, 8.0, flower='none', form='upright', role='structure'),
            S('red', 'Red shrub', 150, 1.2, 1.8, flower='red', form='mounding', role='filler'),
            S('orange', 'Orange bold', 300, 1.2, 1.5, flower='orange', form='bold', role='accent'),
            S('pink', 'Pink shrub', 150, 1.2, 1.8, flower='pink', form='mounding', role='filler'),
            S('edge', 'Red edging', 80, 0.4, 0.5, flower='red', form='mounding', role='edging'),
            S('lilac', 'Purple edging', 80, 0.4, 0.5, flower='purple', form='grassy', role='edging'),
        ]

    def test_one_flower_colour_family_per_design(self):
        from apps.library import layout_engine as E
        specs, by = self._specs(), None
        by = {s.id: s for s in specs}
        for seed in range(6):
            for style in E.STYLES:
                d = E.generate(style, specs, E.Site(10, 12), 60000, seed=seed)
                families = {E.flower_family(by[p['plant_id']]) for p in d['plants']} - {None}
                self.assertLessEqual(len(families), 1, (style, seed, families))
                self.assertEqual(E.check(d['plants'], specs, E.Site(10, 12), 60000,
                                         E.GardenPlan.from_dict(d['garden_plan'])), [], (style, seed))

    def test_customer_picks_are_never_filtered_out(self):
        from apps.library import layout_engine as E
        specs = self._specs()
        for style in E.STYLES:
            # Picked a hot and a cool flower: both appear, the design doesn't pick a side
            d = E.generate(style, specs, E.Site(10, 12), 60000, preferred_ids=['red', 'pink'], seed=2)
            used = {p['plant_id'] for p in d['plants']}
            self.assertTrue({'red', 'pink'} <= used, (style, used))

    def test_roles(self):
        from apps.library import layout_engine as E
        specs = self._specs()
        lay = E.Layout(E.Site(10, 12), specs)
        # The specimen is the plant meant as one, not the dearer bamboo screen
        self.assertEqual(E._specimen(specs, set(), lay).id, 'fan')
        # Screens are made of structure plants; edging plants run along the border
        self.assertEqual(E._screen_species(specs, 'tall', set(), lay).id, 'bamboo')
        import random
        pick = E._pick(specs, 'low', set(), lay, random.Random(0), role='edging')
        self.assertIn(pick.id, {'edge', 'lilac'})
        # No looks set anywhere: chosen exactly as before (the dearest tall plant is the specimen)
        plain = [E.PlantSpec(s.id, s.name, s.price, s.stock, s.height, s.spacing, mature=s.mature) for s in specs]
        self.assertEqual(E._specimen(plain, set(), E.Layout(E.Site(10, 12), plain)).id, 'bamboo')

    def test_palette_contrasts_shapes(self):
        import random
        from apps.library import layout_engine as E
        # (no pink: a pink first pick would rightly stand alone, the cool family having no other mid plant)
        specs = [s for s in self._specs() if s.id != 'pink']
        for seed in range(10):
            lay = E.Layout(E.Site(10, 12), specs)
            mids = E._palette(specs, 'mid', set(), random.Random(seed), lay, role='filler')
            self.assertEqual(len(mids), 2)
            self.assertNotEqual(mids[0].form, mids[1].form, seed)   # a mound and a bold plant, not two mounds

    def test_inventory_api_and_sample_command(self):
        from io import StringIO
        from django.core.management import call_command
        from apps.library.models import InventoryItem, StaffProfile
        office = User.objects.create_user(username='looksoffice', password='pw', is_staff=True)
        StaffProfile.objects.create(user=office, role='OFFICE_ADMIN')
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {RefreshToken.for_user(office).access_token}')
        plant = InventoryItem.objects.create(name='Hibiscus', category='plant', unit_price=150, stock_quantity=3)
        url = f'/api/inventory/{plant.id}/'
        r = self.client.patch(url, {'flower_color': 'pink', 'plant_form': 'mounding'}, format='multipart')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual((r.data['flower_color'], r.data['plant_form'], r.data['design_role']), ('pink', 'mounding', ''))
        self.assertEqual(self.client.patch(url, {'flower_color': 'blue'}, format='multipart').status_code, 400)
        # The sample command fills only what's empty: the owner's pink hibiscus stays pink
        call_command('load_sample_prices', stdout=StringIO())
        plant.refresh_from_db()
        self.assertEqual((plant.flower_color, plant.foliage_color, plant.plant_form, plant.design_role),
                         ('pink', 'dark_green', 'mounding', 'filler'))
        # …and the years until fully grown, only where empty: the owner's own value stays
        self.assertEqual(plant.years_to_mature, 3)
        plant.years_to_mature = 5
        plant.save(update_fields=['years_to_mature'])
        call_command('load_sample_prices', stdout=StringIO())
        plant.refresh_from_db()
        self.assertEqual(plant.years_to_mature, 5)
        # …and a sample specimen size, also only where empty
        self.assertEqual((int(plant.specimen_price), plant.specimen_height), (450, 1.2))
        # Groundcovers get theirs too: the years until they close into a carpet (fast mani-mani, slow mondo)
        years = dict(InventoryItem.objects.filter(is_groundcover=True).values_list('name', 'years_to_mature'))
        self.assertEqual(years.get('Mani-mani (Arachis pintoi)'), 1)
        self.assertEqual(years.get('Mondo grass'), 3)
        # Hardscape never keeps looks
        rock = InventoryItem.objects.create(name='Rock', category='hardscape', unit_price=400, stock_quantity=3)
        r = self.client.patch(f'/api/inventory/{rock.id}/', {'flower_color': 'red'}, format='multipart')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data['flower_color'], '')

    def test_ai_prompt_lists_looks(self):
        from apps.library import garden_ai, layout_engine as E
        spec = self._specs()[3]
        self.assertEqual(garden_ai._looks(spec), ', flowers orange, bold, role accent')
        self.assertEqual(garden_ai._looks(E.PlantSpec('x', 'X', 1, 1, 1.0, 1.0)), '')



class FeatureTypeTests(APITestCase):
    """Pots, garden lights and water features (InventoryItem.feature_type): placed the way a designer places them —
    a water feature where the eye lands across the lawn, pots framing the way in and the seating, lights along the
    walkways and round the lawn — inside every layout rule, with limits by yard size and a power-point note."""

    def _specs(self):
        from apps.library import layout_engine as E
        S = lambda i, n, p, h, m: E.PlantSpec(i, n, p, 300, h, E.spacing_for(m), mature=m)
        plants = [S('palm', 'Palm', 900, 2.0, 6.0), S('shrub', 'Shrub', 150, 1.2, 1.8), S('edge', 'Edging', 80, 0.4, 0.5)]
        F = lambda i, n, k, size: E.PlantSpec(i, n, 500, 60, size, E.feature_spacing(k, size), kind=k)
        feats = {k: F(k, n, k, size) for k, n, size in (('seat', 'Bench', 0.9), ('pot', 'Urn', 0.7),
                                                       ('light', 'Path light', 0.5), ('water', 'Fountain', 1.2),
                                                       ('rock', 'Rock', 0.6))}
        return plants, feats

    def test_feature_kind_by_type_else_category(self):
        from types import SimpleNamespace as N
        from apps.library import layout_engine as E
        self.assertEqual(E.feature_kind(N(category='furniture', feature_type='')), 'seat')
        self.assertEqual(E.feature_kind(N(category='hardscape', feature_type='')), 'rock')
        self.assertEqual(E.feature_kind(N(category='furniture', feature_type='pot')), 'pot')
        self.assertEqual(E.feature_kind(N(category='hardscape', feature_type='water')), 'water')

    def test_every_style_places_them_within_the_rules(self):
        from apps.library import layout_engine as E
        plants, f = self._specs()
        feats = [(f['seat'], 1), (f['pot'], 4), (f['light'], 8), (f['water'], 1), (f['rock'], 3)]
        every = plants + [s for s, _ in feats]
        for site in (E.Site(10, 12), E.Site(16, 20), E.Site(3.5, 3.5)):
            for style in E.STYLES:
                for seed in (0, 1):
                    d = E.generate(style, plants, site, 80000, seed=seed, features=feats)
                    plan = E.GardenPlan.from_dict(d['garden_plan'])
                    self.assertEqual(E.check(d['plants'], every, site, 80000, plan), [], (site.width, style, seed))
                    if site.width >= 10:
                        ids = [p['plant_id'] for p in d['plants']]
                        self.assertEqual((ids.count('water'), ids.count('pot'), ids.count('light')), (1, 4, 8),
                                         (site.width, style, seed))
                        self.assertTrue(any('power point' in n for n in d['feature_notes']), d['feature_notes'])

    def test_where_they_go(self):
        from apps.library import layout_engine as E
        plants, f = self._specs()
        site = E.Site(16, 20)
        d = E.generate('Symmetrical', plants, site, 80000, seed=1, features=[(f['water'], 1), (f['pot'], 2), (f['light'], 6)])
        plan = E.GardenPlan.from_dict(d['garden_plan'])
        cx = (plan.lawn[1] + plan.lawn[2]) / 2
        water = [p for p in d['plants'] if p['plant_id'] == 'water'][0]
        # The fountain heads the formal axis, in the back bed seen across the lawn
        self.assertAlmostEqual(water['x'], cx, delta=0.3)
        self.assertLess(water['z'], plan.lawn[3])
        # A matching pair of specimens frames it (the axis is taken), mirrored about the axis
        palms = sorted((p for p in d['plants'] if p['plant_id'] == 'palm'), key=lambda p: p['x'])
        self.assertGreaterEqual(len(palms), 2)
        self.assertAlmostEqual(palms[0]['x'] + palms[-1]['x'], 2 * cx, delta=0.05)
        # The pair of pots frames the way in from the house, either side of the gap in the front border
        x0, x1, z0, z1 = plan.entry
        pots = sorted((p for p in d['plants'] if p['plant_id'] == 'pot'), key=lambda p: p['x'])
        self.assertLess(pots[0]['x'], x0)
        self.assertGreater(pots[1]['x'], x1)
        self.assertTrue(all(z0 - 1.3 <= p['z'] <= z1 + 1.3 for p in pots), pots)
        # Lights: the first ones line the way in, then round the lawn (in the beds, never on it)
        lights = [p for p in d['plants'] if p['plant_id'] == 'light']
        self.assertEqual(len(lights), 6)
        self.assertTrue(any(z0 - 0.5 <= p['z'] <= z1 + 0.5 and abs(p['x'] - (x0 + x1) / 2) < 2.0 for p in lights))
        self.assertFalse([p for p in lights if plan.depth_inside(p['x'], p['z']) > 0])

    def test_lights_and_rocks_leave_room_for_tall_plants(self):
        """A plant may spread over a light, a pot or a boulder at its foot: the tall layer survives them."""
        from apps.library import layout_engine as E
        plants, f = self._specs()
        for style in E.STYLES:
            d = E.generate(style, plants, E.Site(10, 12), 80000, seed=1, features=[(f['light'], 10), (f['rock'], 3)])
            self.assertIn('palm', [p['plant_id'] for p in d['plants']], style)
        self.assertLess(E.min_distance(f['light'], plants[0]), 0.6)
        self.assertEqual(E.min_distance(f['water'], plants[0]), (f['water'].spacing + plants[0].spacing) / 2)

    def test_api_limits_and_seat_count_by_kind(self):
        from apps.library.models import InventoryItem
        from apps.library.garden_ai import feature_limits
        self.assertEqual(feature_limits(120), {'pot': 12, 'light': 20, 'water': 1})
        self.assertEqual(feature_limits(20), {'pot': 2, 'light': 4, 'water': 1})
        self.assertEqual(feature_limits(200)['water'], 2)
        user = User.objects.create_user(username='featuser', password='pw')
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {RefreshToken.for_user(user).access_token}')
        InventoryItem.objects.create(id=1, name='Palm', category='plant', unit_price=800, stock_quantity=10, real_world_size=4.0)
        InventoryItem.objects.create(id=2, name='Rose', category='plant', unit_price=200, stock_quantity=60, real_world_size=0.5)
        InventoryItem.objects.create(id=60, name='Bench', category='furniture', unit_price=3000, stock_quantity=4,
                                     real_world_size=0.8, model_file='outdoor_bench.glb')
        InventoryItem.objects.create(id=61, name='Glazed urn', category='furniture', feature_type='pot', unit_price=900,
                                     stock_quantity=10, real_world_size=0.7, model_file='urn.glb')
        InventoryItem.objects.create(id=62, name='Path light', category='hardscape', feature_type='light', unit_price=400,
                                     stock_quantity=40, real_world_size=0.3, model_file='path_light.glb')
        InventoryItem.objects.create(id=63, name='Fountain', category='hardscape', feature_type='water', unit_price=8000,
                                     stock_quantity=3, real_world_size=1.2, model_file='fountain.glb')
        url = reverse('generate-layouts')
        base = {'budget': 120000, 'lot_width': 10, 'lot_length': 12}
        # Two seats and four pots (furniture, but pots): not "too many seats"
        r = self.client.post(url, {**base, 'features': [{'id': 60, 'quantity': 2}, {'id': 61, 'quantity': 4},
                                                         {'id': 62, 'quantity': 6}, {'id': 63, 'quantity': 1}]}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        for d in r.data['designs']:
            ids = [p['plant_id'] for p in d['plants']]
            self.assertEqual((ids.count('60'), ids.count('61'), ids.count('62'), ids.count('63')), (2, 4, 6, 1), d['design_name'])
            self.assertTrue(any('power point' in n for n in d['adjustments']), d['adjustments'])
        for features, msg in [([{'id': 63, 'quantity': 2}], 'at most 1 water features'),
                              ([{'id': 62, 'quantity': 21}], 'at most 20 garden lights'),
                              ([{'id': 61, 'quantity': 13}], 'at most 12 pots')]:
            r = self.client.post(url, {**base, 'features': features}, format='json')
            self.assertEqual(r.status_code, 400, features)
            self.assertIn(msg, r.data['error'])

    def test_inventory_field_and_pricing(self):
        from apps.library.models import InventoryItem, StaffProfile
        from apps.library.pricing import is_small_stone, layer_of
        office = User.objects.create_user(username='featoffice', password='pw', is_staff=True)
        StaffProfile.objects.create(user=office, role='OFFICE_ADMIN')
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {RefreshToken.for_user(office).access_token}')
        light = InventoryItem.objects.create(name='Solar light', category='hardscape', unit_price=400, stock_quantity=5,
                                             real_world_size=0.3)
        self.assertTrue(is_small_stone(light))   # no type yet: a small hardscape item is a stone, as before
        r = self.client.patch(f'/api/inventory/{light.id}/', {'feature_type': 'light'}, format='multipart')
        self.assertEqual(r.status_code, 200, r.data)
        light.refresh_from_db()
        self.assertEqual(light.feature_type, 'light')
        self.assertFalse(is_small_stone(light))   # a small light is not a stone: placed and priced as a light
        self.assertEqual(layer_of(light), 'other')
        self.assertEqual(self.client.patch(f'/api/inventory/{light.id}/', {'feature_type': 'lamp'},
                                           format='multipart').status_code, 400)
        plant = InventoryItem.objects.create(name='Fern', category='plant', unit_price=150, stock_quantity=3)
        r = self.client.patch(f'/api/inventory/{plant.id}/', {'feature_type': 'pot'}, format='multipart')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data['feature_type'], '')   # plants are placed as plants


class JobMaterialsTests(APITestCase):
    """Panel revision 1: the crew check stock out for a job, return leftovers and record losses (job_materials.py)."""

    def setUp(self):
        from apps.library.models import GardenDesign, InventoryItem, ServiceBooking, StaffProfile
        from django.utils import timezone
        self.office = User.objects.create_user('office', 'o@example.com', 'pw', is_staff=True)
        StaffProfile.objects.create(user=self.office, role='OFFICE_ADMIN')
        self.juan = User.objects.create_user('juan', 'j@example.com', 'pw', is_staff=True, first_name='Juan')
        StaffProfile.objects.create(user=self.juan, role='FIELD_CREW')
        self.other = User.objects.create_user('pedro', 'p@example.com', 'pw', is_staff=True)
        StaffProfile.objects.create(user=self.other, role='FIELD_CREW')
        self.customer = User.objects.create_user('cust', 'c@example.com', 'pw')
        self.palm = InventoryItem.objects.create(name='Areca Palm', category='plant', unit_price=500, stock_quantity=10,
                                                 reorder_level=5)
        self.fern = InventoryItem.objects.create(name='Fern', category='plant', unit_price=100, stock_quantity=20)
        self.soil = InventoryItem.objects.create(name='Garden soil bag', category='hardscape', unit_price=90, stock_quantity=50)
        placed = [{'plant_id': self.palm.id}] * 4 + [{'plant_id': self.fern.id}] * 6 + [{'plant_id': self.fern.id, 'is_existing': True}]
        design = GardenDesign.objects.create(name='D', user=self.customer, placed_items=placed)
        self.job = ServiceBooking.objects.create(user=self.customer, service_type='Softscape', status='Preparing',
                                                 scheduled_date=timezone.localdate(), design=design)
        self.job.assigned_crew.set([self.juan])

    def _as(self, user):
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {RefreshToken.for_user(user).access_token}')

    def _post(self, what, lines, **extra):
        return self.client.post(f'/api/bookings/{self.job.id}/{what}/', {'lines': lines}, format='json', **extra)

    def _stock(self, item):
        item.refresh_from_db()
        return item.stock_quantity

    def test_checkout_takes_stock_and_links_the_job(self):
        from apps.library.models import StockMovement
        self._as(self.juan)
        r = self._post('checkout', [{'item_id': self.palm.id, 'quantity': 4}, {'item_id': self.fern.id, 'quantity': 6}])
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual((self._stock(self.palm), self._stock(self.fern)), (6, 14))
        m = StockMovement.objects.get(item=self.palm, reason='job_out')
        self.assertEqual((m.change, m.shelf_change, m.booking_id, m.user_id), (-4, -4, self.job.id, self.juan.id))
        palm = next(row for row in r.data['rows'] if row['item_id'] == self.palm.id)
        self.assertEqual((palm['planned'], palm['taken'], palm['left_to_take'], palm['extra']), (4, 4, 0, False))
        self.assertEqual(r.data['extra'], [])

    def test_a_short_line_refuses_the_whole_load(self):
        self._as(self.juan)
        r = self._post('checkout', [{'item_id': self.fern.id, 'quantity': 6}, {'item_id': self.palm.id, 'quantity': 11}])
        self.assertEqual(r.status_code, 400)
        self.assertIn('Only 10 Areca Palm in stock', r.data['error'])
        self.assertEqual((self._stock(self.palm), self._stock(self.fern)), (10, 20))   # nothing taken

    def test_units_held_for_shop_orders_cannot_be_taken(self):
        self.palm.stock_quantity, self.palm.reserved_quantity = 3, 2
        self.palm.save()
        self._as(self.juan)
        r = self._post('checkout', [{'item_id': self.palm.id, 'quantity': 4}])
        self.assertEqual(r.status_code, 400)
        self.assertIn('(2 more held for shop orders)', r.data['error'])

    def test_who_and_when(self):
        self._as(self.other)   # crew not on this job: it isn't theirs to see
        self.assertEqual(self._post('checkout', [{'item_id': self.palm.id, 'quantity': 1}]).status_code, 404)
        self._as(self.customer)
        self.assertEqual(self._post('checkout', [{'item_id': self.palm.id, 'quantity': 1}]).status_code, 403)
        self._as(self.office)
        self.assertEqual(self._post('checkout', [{'item_id': self.palm.id, 'quantity': 1}]).status_code, 200)
        for st in ('Pending', 'For Review', 'Finished', 'Cancelled'):
            self.job.status = st
            self.job.save(update_fields=['status'])
            self.assertEqual(self._post('checkout', [{'item_id': self.palm.id, 'quantity': 1}]).status_code, 400, st)

    def test_returns_and_losses_cannot_exceed_what_is_out(self):
        from apps.library.models import StockMovement
        self._as(self.juan)
        self._post('checkout', [{'item_id': self.palm.id, 'quantity': 5}])
        r = self._post('return', [{'item_id': self.palm.id, 'quantity': 4, 'damaged': 2}])
        self.assertEqual(r.status_code, 400)
        self.assertIn('Only 5 Areca Palm are still out', r.data['error'])
        r = self._post('return', [{'item_id': self.palm.id, 'quantity': 1, 'damaged': 1}])
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(self._stock(self.palm), 6)                       # 10 − 5 + 1 back; the lost one is just recorded
        lost = StockMovement.objects.get(reason='job_lost')
        self.assertEqual((lost.change, lost.units, lost.booking_id), (0, 1, self.job.id))
        row = next(x for x in r.data['rows'] if x['item_id'] == self.palm.id)
        self.assertEqual((row['taken'], row['returned'], row['damaged'], row['out'], row['over_plan']), (5, 1, 1, 4, 0))
        self.assertEqual(self._post('return', [{'item_id': self.palm.id, 'quantity': 4}]).status_code, 400)   # 3 left
        self.assertEqual(self._post('return', [{'item_id': self.fern.id, 'quantity': 1}]).status_code, 400)   # never taken

    def test_an_offline_resend_takes_stock_once(self):
        self._as(self.juan)
        for _ in range(2):
            r = self._post('checkout', [{'item_id': self.palm.id, 'quantity': 3}], HTTP_IDEMPOTENCY_KEY='load-truck-123456')
            self.assertEqual(r.status_code, 200)
        self.assertEqual(self._stock(self.palm), 7)

    def test_checkout_crossing_the_alert_level_warns_the_office(self):
        from apps.library.models import Notification
        self._as(self.juan)
        self._post('checkout', [{'item_id': self.palm.id, 'quantity': 6}])   # 10 → 4, alert level 5
        self.assertTrue(Notification.objects.filter(user=self.office, kind='stock_low').exists())

    def test_extra_items_are_flagged(self):
        from apps.library.models import Notification, StockMovement
        self._as(self.juan)
        r = self._post('checkout', [{'item_id': self.soil.id, 'quantity': 3}])
        self.assertEqual(r.data['extra'], ['3 Garden soil bag'])
        self.assertTrue(next(x for x in r.data['rows'] if x['item_id'] == self.soil.id)['extra'])
        self.assertIn('extra, not in the plan', StockMovement.objects.get(reason='job_out').note)
        n = Notification.objects.get(user=self.office, kind='materials_extra')
        self.assertIn('3 Garden soil bag', n.message)

    def test_sign_off_warns_about_materials_not_accounted_for(self):
        from apps.library.models import Notification
        from unittest import mock
        self._as(self.juan)
        self._post('checkout', [{'item_id': self.palm.id, 'quantity': 6}, {'item_id': self.fern.id, 'quantity': 6}])
        self.job.status = 'Installing'
        self.job.save(update_fields=['status'])
        with mock.patch('apps.library.field_work.sign_off_blockers', return_value=[]):
            r = self.client.patch(f'/api/bookings/{self.job.id}/update_status/', {'status': 'For Review'}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data['materials_warning'], ['2 Areca Palm'])   # 6 out, 4 planted per the design
        self.assertTrue(Notification.objects.filter(user=self.office, kind='materials_unaccounted').exists())

    def test_the_numbers_add_up_and_the_history_says_who(self):
        self._as(self.juan)
        self._post('checkout', [{'item_id': self.fern.id, 'quantity': 8}])
        self._post('return', [{'item_id': self.fern.id, 'quantity': 2}])
        r = self.client.get(f'/api/bookings/{self.job.id}/materials/')
        fern = next(x for x in r.data['rows'] if x['item_id'] == self.fern.id)
        self.assertEqual((fern['planned'], fern['taken'], fern['returned'], fern['out'], fern['available_now']),
                         (6, 8, 2, 6, 14))                                  # the existing fern isn't planned
        palm = next(x for x in r.data['rows'] if x['item_id'] == self.palm.id)
        self.assertEqual((palm['planned'], palm['taken'], palm['left_to_take']), (4, 0, 4))
        self.assertEqual([(h['reason'], h['quantity'], h['user_name']) for h in r.data['history']],
                         [('job_return', 2, 'Juan'), ('job_out', 8, 'Juan')])
        self.assertEqual(r.data['still_out'], 6)

    def test_short_for_upcoming_jobs(self):
        self.palm.stock_quantity = 3
        self.palm.save()
        self._as(self.office)
        r = self.client.get('/api/bookings/materials-short/')
        self.assertEqual([(x['name'], x['needed'], x['in_stock'], x['short']) for x in r.data['rows']],
                         [('Areca Palm', 4, 3, 1)])

    def test_the_office_can_take_back_stock_from_a_cancelled_job(self):
        self._as(self.juan)
        self._post('checkout', [{'item_id': self.palm.id, 'quantity': 4}])
        self.job.status = 'Cancelled'
        self.job.save(update_fields=['status'])
        self.assertEqual(self._post('return', [{'item_id': self.palm.id, 'quantity': 4}]).status_code, 400)   # crew: no
        self._as(self.office)
        self.assertEqual(self._post('return', [{'item_id': self.palm.id, 'quantity': 4}]).status_code, 200)
        self.assertEqual(self._stock(self.palm), 10)
