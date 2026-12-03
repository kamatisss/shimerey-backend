"""Product and service reviews."""
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase
from django.contrib.auth.models import User
from rest_framework_simplejwt.tokens import RefreshToken
from apps.library.models import InventoryItem


class ProductReviewTests(APITestCase):
    def setUp(self):
        from apps.library.models import InventoryItem, Order, OrderItem
        self.user = User.objects.create_user(username='buyer', password='password123')
        self.other = User.objects.create_user(username='other', password='password123')
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {RefreshToken.for_user(self.user).access_token}')

        self.plant = InventoryItem.objects.create(name="Hibiscus", category="plant", unit_price=300)
        self.order = Order.objects.create(
            user=self.user, customer_name='Buyer', customer_email='b@example.com',
            customer_address='Somewhere', total_price=600, status='Delivered',
        )
        self.line = OrderItem.objects.create(order=self.order, item=self.plant, quantity=2, price_at_booking=300)
        self.url = reverse('product-review-list')

    def _post(self, line=None, rating=5):
        return self.client.post(self.url, {'order_item': (line or self.line).id, 'rating': rating,
                                           'comment': 'Healthy plant'}, format='json')

    def test_review_delivered_item(self):
        response = self._post()
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data['product'], self.plant.id)
        self.assertEqual(response.data['order_id'], self.order.id)

    def test_duplicate_review_rejected(self):
        self._post()
        response = self._post()
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('order_item', response.data)

    def test_undelivered_order_rejected(self):
        self.order.status = 'Shipped'
        self.order.save()
        response = self._post()
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_other_users_order_rejected(self):
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {RefreshToken.for_user(self.other).access_token}')
        response = self._post()
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_invalid_rating_rejected(self):
        response = self._post(rating=6)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_requires_auth(self):
        self.client.credentials()
        response = self._post()
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_order_and_inventory_expose_review_data(self):
        self._post(rating=4)
        order = self.client.get(reverse('order-detail', args=[self.order.id])).data
        self.assertEqual(order['items'][0]['review']['rating'], 4)

        item = self.client.get(reverse('inventoryitem-detail', args=[self.plant.id])).data
        self.assertEqual(item['avg_rating'], 4.0)
        self.assertEqual(item['review_count'], 1)

        public = self.client.get(reverse('product-review-public'), {'product': self.plant.id})
        self.assertEqual(public.status_code, status.HTTP_200_OK)
        self.assertEqual(len(public.data), 1)
        self.assertEqual(public.data[0]['product_name'], 'Hibiscus')


class CustomerReviewTests(APITestCase):
    """Landing page review carousel + office moderation."""

    def setUp(self):
        from apps.library.models import (
            StaffProfile, ServiceBooking, ServiceReview, InventoryItem, Order, OrderItem, ProductReview,
        )
        self.admin = User.objects.create_user(username='office', password='pw', is_staff=True)
        StaffProfile.objects.create(user=self.admin, role='OFFICE_ADMIN')
        self.crew = User.objects.create_user(username='crew', password='pw', is_staff=True, first_name='Jun', last_name='Reyes')
        StaffProfile.objects.create(user=self.crew, role='FIELD_CREW')
        self.maria = User.objects.create_user(username='maria@example.com', password='pw', first_name='Maria', last_name='Santos')
        self.nameless = User.objects.create_user(username='secret_handle', password='pw')

        def booking(user, address='12 Mabini St., Makati, Metro Manila'):
            b = ServiceBooking.objects.create(user=user, service_type='Softscape', scheduled_date='2026-10-01',
                                              status='Finished', service_address=address)
            b.assigned_crew.add(self.crew)
            return b

        self.good = ServiceReview.objects.create(booking=booking(self.maria), user=self.maria, rating=5,
                                                 comment='The crew turned our bare yard into a lovely tropical garden.')
        self.dupe = ServiceReview.objects.create(booking=booking(self.maria), user=self.maria, rating=5,
                                                 comment='The crew turned our bare yard into a lovely tropical garden!')
        self.low = ServiceReview.objects.create(booking=booking(self.nameless), user=self.nameless, rating=2,
                                                comment='Arrived two days late and left some soil on the driveway.')
        self.private = ServiceReview.objects.create(booking=booking(self.nameless), user=self.nameless, rating=5,
                                                    comment='Wonderful work, but please keep this to yourselves.', is_public=False)

        plant = InventoryItem.objects.create(name='Monstera', category='plant', unit_price=850, stock_quantity=5)
        order = Order.objects.create(user=self.maria, customer_name='M', customer_email='m@example.com',
                                     customer_address='Addr', total_price=850, status='Delivered')
        self.product_good = ProductReview.objects.create(
            order_item=OrderItem.objects.create(order=order, item=plant, quantity=1, price_at_booking=850),
            product=plant, user=self.maria, rating=4, comment='Arrived healthy and well packed, already growing new leaves.')
        self.junk = ProductReview.objects.create(
            order_item=OrderItem.objects.create(order=order, item=plant, quantity=1, price_at_booking=850),
            product=plant, user=self.maria, rating=5, comment='drdfdfdfdg')

    def _as(self, user):
        if user is None:
            self.client.credentials()
        else:
            self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {RefreshToken.for_user(user).access_token}')

    def _highlights(self, **params):
        self._as(None)
        r = self.client.get('/api/review-highlights/', params)
        self.assertEqual(r.status_code, 200)
        return r.data

    def test_highlights_mix_sources_and_filter_noise(self):
        data = self._highlights()
        ids = [(c['source'], c['id']) for c in data['results']]
        # The near-duplicate, junk text, the 2-star and the private review are all left out
        self.assertEqual(ids, [('service', self.dupe.id), ('product', self.product_good.id)])
        service = data['results'][0]
        self.assertEqual(service['name'], 'Maria S.')
        self.assertEqual(service['context']['city'], 'Makati')
        self.assertEqual(data['results'][1]['context']['link'], f'/shop?product={self.product_good.product_id}')
        body = str(data)
        for private in ('maria@example.com', 'secret_handle', 'Santos', 'Mabini', 'keep this to yourselves'):
            self.assertNotIn(private, body)

    def test_summary_is_honest(self):
        from apps.library.models import ServiceReview
        ServiceReview.objects.filter(pk=self.low.pk).update(is_hidden=True)
        summary = self._highlights()['summary']['service']
        # 3 public reviews (5, 5, 2): the hidden 2-star still counts, the private one doesn't
        self.assertEqual(summary['count'], 3)
        self.assertEqual(summary['average'], 4.0)
        self.assertEqual(summary['distribution']['2'], 1)

    def test_source_filter(self):
        data = self._highlights(source='product')
        self.assertEqual([c['source'] for c in data['results']], ['product'])
        self._as(None)
        self.assertEqual(self.client.get('/api/review-highlights/', {'source': 'x'}).status_code, 400)

    def test_moderation_is_office_only(self):
        for user in (None, self.crew, self.maria):
            self._as(user)
            self.assertIn(self.client.get('/api/review-moderation/').status_code, (401, 403))
            self.assertIn(self.client.patch(f'/api/review-moderation/service/{self.good.id}/', {'is_hidden': True},
                                            format='json').status_code, (401, 403))
        self._as(self.admin)
        r = self.client.get('/api/review-moderation/', {'status': 'needs_reply'})
        self.assertEqual([(x['source'], x['id']) for x in r.data['results']], [('service', self.low.id)])

    def test_featuring_hiding_and_replies(self):
        from apps.library.models import Notification

        def url(src, pk):
            return f'/api/review-moderation/{src}/{pk}/'

        self._as(self.admin)
        # A private review can never be featured
        r = self.client.patch(url('service', self.private.id), {'is_featured': True}, format='json')
        self.assertEqual(r.status_code, 400)
        # Featuring overrides the automatic 4-star+ / quality picks
        self.assertEqual(self.client.patch(url('service', self.low.id), {'is_featured': True}, format='json').status_code, 200)
        r = self.client.patch(url('service', self.low.id), {'reply': 'Sorry about the delay. We have fixed our scheduling.'}, format='json')
        self.assertIsNotNone(r.data['replied_at'])
        self.assertTrue(Notification.objects.filter(user=self.nameless, message__contains='replied to your review').exists())

        first = self._highlights()['results'][0]
        self.assertEqual(first['id'], self.low.id)
        self.assertEqual(first['name'], 'Verified customer')  # no name on the account, never the username
        self.assertIn('scheduling', first['reply'])

        # Hiding removes it from every public list and unfeatures it
        self._as(self.admin)
        r = self.client.patch(url('service', self.low.id), {'is_hidden': True}, format='json')
        self.assertFalse(r.data['is_featured'])
        self.assertNotIn(self.low.id, [c['id'] for c in self._highlights()['results']])
        self.assertNotIn(self.low.id, [x['id'] for x in self.client.get('/api/reviews/public/').data])

    def test_customer_can_submit_a_private_review(self):
        from apps.library.models import ServiceBooking
        booking = ServiceBooking.objects.create(user=self.maria, service_type='maintenance',
                                                scheduled_date='2026-10-02', status='Finished')
        self._as(self.maria)
        r = self.client.post('/api/reviews/', {'booking': booking.id, 'rating': 5, 'is_public': False,
                                               'comment': 'Great, but I would rather this stayed private.'}, format='json')
        self.assertEqual(r.status_code, 201, r.data)
        self.assertFalse(r.data['is_public'])
        self.assertNotIn(r.data['id'], [c['id'] for c in self._highlights(source='service')['results']])

    def test_public_service_reviews_credit_crew_by_first_name(self):
        self._as(None)
        data = self.client.get('/api/reviews/public/').data
        self.assertTrue(data)
        self.assertEqual(data[0]['crew_names'], ['Jun'])
        self.assertNotIn('Reyes', str(data))
