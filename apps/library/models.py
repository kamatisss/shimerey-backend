from decimal import Decimal

from django.db import models
from django.core.validators import MinValueValidator, MaxValueValidator
from django.contrib.auth.models import User
from django.utils import timezone


class InventoryItem(models.Model):
    CATEGORY_CHOICES = [
        ('plant', 'Plant'),
        ('hardscape', 'Hardscape'),
        ('furniture', 'Furniture'),
    ]
    name = models.CharField(max_length=100)
    category = models.CharField(max_length=20, choices=CATEGORY_CHOICES, default='plant')
    # What a furniture / hardscape item is in a design: how the AI Designer places it (layout_engine.place_features).
    # Empty = by category (furniture → seating, hardscape → accent rock). Plants never have one.
    FEATURE_TYPE_CHOICES = [
        ('seat', 'Seating'),
        ('rock', 'Accent rock'),
        ('pot', 'Pot / planter'),
        ('light', 'Garden light'),
        ('water', 'Water feature'),
    ]
    feature_type = models.CharField(max_length=10, choices=FEATURE_TYPE_CHOICES, blank=True, default='',
                                    help_text="How the AI Designer places it. Empty = by category. Not for plants.")
    description = models.TextField(blank=True)
    # Available to sell: what the shop, the AI Designer and checkout can still take (inventory.py)
    stock_quantity = models.IntegerField(default=0)
    # Sold but not packed yet: still on the shelf, no longer for sale. On the shelf = stock_quantity + this.
    reserved_quantity = models.PositiveIntegerField(default=0)
    unit_price = models.DecimalField(max_digits=10, decimal_places=2)
    image_url = models.CharField(max_length=500, blank=True)
    # A 3D model's file name: one bundled with the frontend (e.g. "bamboo.glb", public/models/, data/modelCatalog.js)
    # or one the office uploaded (UploadedModel, e.g. "boston-fern-3fa9c1.glb"). Blank = shop only, not placeable in 3D.
    model_file = models.CharField(max_length=100, blank=True, default='')
    real_world_size = models.FloatField(default=1.0, help_text="Metres at established size (1–2 years after planting): height for plants and furniture, longest side for hardscape")
    spacing_cm = models.IntegerField(
        null=True, blank=True,
        help_text="Recommended on-center planting spacing in centimetres (e.g. 45 = 45 cm OC)"
    )
    thumbnail = models.ImageField(upload_to='thumbnails/', null=True, blank=True)
    # Archived items leave the shop, Studio and AI Designer but keep order history and designs intact
    is_active = models.BooleanField(default=True, db_index=True)
    # At or below this many units the item counts as low stock (cheap plants and benches differ)
    reorder_level = models.PositiveIntegerField(default=10)

    # Botanical compatibility attributes (used by AI Designer & 3D Studio to warn about companion conflicts)
    SUNLIGHT_CHOICES = [
        ('full_sun', 'Full Sun'),
        ('partial_shade', 'Partial Shade'),
        ('full_shade', 'Full Shade'),
    ]
    WATER_CHOICES = [
        ('low', 'Low / Drought Tolerant'),
        ('moderate', 'Moderate Moisture'),
        ('high', 'High Moisture'),
    ]
    sunlight = models.CharField(max_length=20, choices=SUNLIGHT_CHOICES, default='full_sun', blank=True)
    water_need = models.CharField(max_length=20, choices=WATER_CHOICES, default='moderate', blank=True)
    # Groundcover (mani-mani, mondo grass…): planted as a carpet over the beds, not one by one. Priced per m² covered
    # (unit_price), filled in automatically by the AI Designer; never placed as single plants.
    is_groundcover = models.BooleanField(default=False)
    is_invasive = models.BooleanField(
        default=False,
        help_text="True if species has aggressive rhizomatous/root spread requiring isolation (e.g. Bamboo)"
    )
    # Growth: real_world_size is the ESTABLISHED height (~2 years after planting, what the 3D view and
    # the AI layout use). These two put it in context for the customer (Studio height label).
    planting_height = models.FloatField(null=True, blank=True,
                                        help_text="Metres tall when we plant it (nursery size). Plants only.")
    mature_height = models.FloatField(null=True, blank=True,
                                      help_text="Metres tall when fully grown, in a home garden. Plants only.")
    # Width (spread) at the same three stages: plants don't widen at the rate they grow taller (a palm's
    # crown hardly widens, a plumeria's canopy spreads into an umbrella), so the 3D growth view scales
    # width and height separately. Plants only; all three empty = width follows height.
    planting_spread = models.FloatField(null=True, blank=True,
                                        help_text="Metres wide when we plant it. Plants only.")
    established_spread = models.FloatField(null=True, blank=True,
                                           help_text="Metres wide about 2 years after planting. Plants only.")
    mature_spread = models.FloatField(null=True, blank=True,
                                      help_text="Metres wide when fully grown, in a home garden. Plants only.")
    # When "fully grown" is: a banana gets there in about 2 years, a plumeria in 10–15. The 3D view's "Fully grown"
    # card and the proposal say it, so customers don't read the fully grown garden as next year's. Plants only.
    years_to_mature = models.PositiveSmallIntegerField(null=True, blank=True,
                                                       help_text="About how many years after planting it is fully grown. Plants only.")
    # Specimen size: bigger nursery stock the customer can choose per plant (installed jobs), at its own price.
    # Same stock count as the standard size. Both set, or neither (pricing.py, the 3D views' head start).
    specimen_price = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True,
                                         help_text="Price of one plant in the bigger specimen size. Empty = not offered. Plants only.")
    specimen_height = models.FloatField(null=True, blank=True,
                                        help_text="Metres tall when planted in the specimen size. Plants only.")

    # Looks: how the AI Designer combines plants for a pleasing design, not just one that fits (layout_engine:
    # one flower-colour family per design, contrasting shapes side by side, each plant in the job it's good at).
    # Plants only; empty = not set yet (the plant is then chosen by its height alone, as before).
    FLOWER_COLOR_CHOICES = [
        ('none', 'No showy flowers'),
        ('red', 'Red'),
        ('orange', 'Orange'),
        ('yellow', 'Yellow'),
        ('pink', 'Pink'),
        ('purple', 'Purple'),
        ('white', 'White'),
    ]
    FOLIAGE_COLOR_CHOICES = [
        ('green', 'Green'),
        ('dark_green', 'Dark green'),
        ('lime', 'Lime / golden'),
        ('variegated', 'Variegated'),
        ('red_purple', 'Red / purple'),
        ('silver', 'Silver / grey'),
    ]
    FORM_CHOICES = [
        ('upright', 'Upright'),
        ('mounding', 'Mounding'),
        ('spreading', 'Spreading / umbrella'),
        ('palm', 'Palm'),
        ('bold', 'Bold leaves (paddle, strap)'),
        ('grassy', 'Grassy / fine'),
    ]
    ROLE_CHOICES = [
        ('specimen', 'Specimen (focal point)'),
        ('structure', 'Structure (screen, hedge, frame)'),
        ('filler', 'Filler (fills the beds)'),
        ('edging', 'Edging (front border)'),
        ('accent', 'Accent (a spot of colour)'),
    ]
    flower_color = models.CharField(max_length=10, choices=FLOWER_COLOR_CHOICES, blank=True, default='',
                                    help_text="Main flower colour; 'none' = grown for its leaves. Plants only.")
    foliage_color = models.CharField(max_length=12, choices=FOLIAGE_COLOR_CHOICES, blank=True, default='',
                                     help_text="Leaf colour. Plants only.")
    plant_form = models.CharField(max_length=10, choices=FORM_CHOICES, blank=True, default='',
                                  help_text="Shape of the plant. Plants only.")
    design_role = models.CharField(max_length=10, choices=ROLE_CHOICES, blank=True, default='',
                                   help_text="The job it does best in a design. Plants only; empty = by its height.")
    # Beside a swimming pool the customer has (layout_engine.pool_setback): 'keep_away' = drops leaves, flowers or
    # fruit into the water, has thorns or spines for bare feet, or roots that lift paving (3 m from the water);
    # 'ok' = clean and safe at the deck's edge (only its crown kept off the water); '' = by its height.
    NEAR_POOL_CHOICES = [
        ('ok', 'Fine beside a pool'),
        ('keep_away', 'Keep away from a pool'),
    ]
    near_pool = models.CharField(max_length=10, choices=NEAR_POOL_CHOICES, blank=True, default='',
                                 help_text="Beside a swimming pool. Plants only; empty = by its height (trees kept back).")

    class Meta:
        ordering = ['category', 'name']

    def __str__(self):
        return f"{self.name} (₱{self.unit_price})"

    @property
    def is_low_stock(self):
        return self.stock_quantity <= self.reorder_level

    @property
    def on_shelf(self):
        """What is physically there: available to sell plus units held for orders not packed yet."""
        return self.stock_quantity + self.reserved_quantity


class StockMovement(models.Model):
    """Every change to an item's stock, newest first: who, why, by how much, and what was left."""
    REASONS = [
        ('opening',   'Opening stock'),
        ('restock',   'Restock / delivery received'),
        ('damaged',   'Damaged, dead or lost'),
        ('count',     'Stock count correction'),
        ('sale',      'Sold (order): held until packed'),
        ('packed',    'Packed for an order: left the shelf'),
        ('released',  'Back for sale (order cancelled or expired before packing)'),
        ('returned',  'Back on the shelf (packed order cancelled)'),
        ('job_out',   'Taken for a job (crew checkout)'),
        ('job_return', 'Returned from a job (leftovers)'),
        ('job_lost',  'Lost or died on a job (already taken out)'),
    ]
    item = models.ForeignKey(InventoryItem, on_delete=models.CASCADE, related_name='stock_movements')
    # change / quantity_after: what is available to sell. shelf_change: what physically came or went (a sale
    # holds units on the shelf: 0; packing takes them off: −n). Rows from before holds existed have no shelf numbers.
    change = models.IntegerField()
    quantity_after = models.IntegerField()
    shelf_change = models.IntegerField(null=True, blank=True)
    reserved_after = models.IntegerField(null=True, blank=True)
    order = models.ForeignKey('Order', on_delete=models.SET_NULL, null=True, blank=True, related_name='stock_movements')
    # The job it was taken for or returned from (job_materials.py, capstone panel revision 1)
    booking = models.ForeignKey('ServiceBooking', on_delete=models.SET_NULL, null=True, blank=True,
                                related_name='stock_movements')
    # job_lost changes no stock (the units left with the checkout): how many is kept here
    units = models.PositiveIntegerField(null=True, blank=True)
    reason = models.CharField(max_length=10, choices=REASONS)
    note = models.CharField(max_length=200, blank=True, default='')
    user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at', '-id']

    def __str__(self):
        return f"{self.item_id}: {self.change:+d} ({self.reason}) → {self.quantity_after}"


class GardenImage(models.Model):
    image = models.ImageField(upload_to='gardens/')
    depth_map = models.ImageField(upload_to='depth/', null=True, blank=True)
    normal_map_url = models.CharField(max_length=255, blank=True)
    rock_mask_url = models.CharField(max_length=255, blank=True)
    grass_mask_url = models.CharField(max_length=255, blank=True)
    uploaded_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"GardenImage #{self.pk} ({self.uploaded_at:%Y-%m-%d})"


class GardenDesign(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE, null=True, blank=True)
    name = models.CharField(max_length=100, default='Untitled Design')
    garden_image = models.ForeignKey(GardenImage, on_delete=models.SET_NULL, null=True, blank=True)
    original_image_url = models.CharField(max_length=500, blank=True)
    reference_image_url = models.CharField(
        max_length=1000, blank=True, default='',
        help_text="Garden background photo URL used for AR overlay in staff preview"
    )
    depth_data = models.JSONField(default=dict, blank=True,
                                  help_text="Stores depth/normal/mask URLs")
    placed_items = models.JSONField(default=list,
                                    help_text="[{product_id, position, rotation, scale}]")
    plant_breakdown = models.JSONField(
        default=list, blank=True,
        help_text="[{plant_id, name, quantity, unit_price, subtotal}] — AI-generated procurement list"
    )
    dimensions = models.JSONField(default=dict, blank=True,
                                  help_text="{width, length, terrain_type}")
    total_cost = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    # Snapshot of the estimate (lines + rates) the customer saw — rate changes never rewrite it
    cost_estimate = models.JSONField(default=dict, blank=True)
    terrain_height = models.FloatField(default=1.5)
    time_of_day = models.FloatField(default=14.0)
    STATUS_CHOICES = [
        ('draft', 'Draft'),
        ('submitted', 'Submitted'),
        ('approved', 'Approved'),
        ('rejected', 'Rejected'),
    ]
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='draft')
    # Goes up on every change, so an approval names the exact version the customer saw (design_review.py)
    revision = models.PositiveIntegerField(default=1)
    # A small picture of the garden for the design cards (design_preview.py): drawn by the customer's
    # browser after a save and uploaded; preview_revision = the version it shows (older = out of date)
    preview = models.ImageField(upload_to='design_previews/%Y/%m/', null=True, blank=True)
    preview_revision = models.PositiveIntegerField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-updated_at']

    def __str__(self):
        return f"{self.name} ({self.created_at:%Y-%m-%d})"


class BlackoutDate(models.Model):
    date = models.DateField(unique=True)
    reason = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['date']

    def __str__(self):
        return f"Blackout: {self.date}"


def _default_milestones():
    return [
        {"id": "site_prep",      "label": "Site Preparation",  "completed": False, "completed_at": None},
        {"id": "plant_sourcing", "label": "Plant Sourcing",     "completed": False, "completed_at": None},
        {"id": "installation",   "label": "Installation",       "completed": False, "completed_at": None},
        {"id": "cleanup",        "label": "Cleanup & Handover", "completed": False, "completed_at": None},
    ]


class ServiceBooking(models.Model):
    SERVICE_CHOICES = [
        ('maintenance', 'Maintenance'),
        ('consultation', 'Consultation'),
        ('hardscaping', 'Full Hardscaping'),
        ('Softscape', 'Softscape / Planting Services'),
    ]
    STATUS_CHOICES = [
        ('Pending',    'Pending'),
        ('Preparing',  'Preparing'),
        ('Installing', 'Installing'),
        # Field crew submit finished work here; an office admin signs it off → Finished
        ('For Review', 'Awaiting Sign-off'),
        ('Finished',   'Finished'),
        ('Cancelled',  'Cancelled'),
    ]

    user = models.ForeignKey(User, on_delete=models.CASCADE)
    service_type = models.CharField(max_length=50, choices=SERVICE_CHOICES)
    scheduled_date = models.DateField()
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='Pending')
    contact_number = models.CharField(max_length=20, blank=True, default='')
    preferred_time = models.CharField(max_length=50, blank=True, default='')
    service_address = models.TextField(blank=True, default='')
    notes = models.TextField(blank=True)
    design = models.ForeignKey('GardenDesign', on_delete=models.SET_NULL, null=True, blank=True, related_name='bookings')

    # GPS coordinates of the project site: the customer's map pin (addresses.py), used for the crew's
    # geofenced check-in and navigation. service_address is the same address as readable text.
    site_lat = models.FloatField(null=True, blank=True, help_text="Project site GPS latitude")
    site_lng = models.FloatField(null=True, blank=True, help_text="Project site GPS longitude")
    # The structured address it came from (town / barangay PSGC codes, street, landmark, pin source)
    address_detail = models.JSONField(default=dict, blank=True)
    # Last "on my way" sent to the customer by the crew (shown on the job; stops repeat sends)
    crew_on_way_at = models.DateTimeField(null=True, blank=True)
    # When the crew arrived at the pin (crew_location.arrived — checked against the site pin)
    crew_arrived_at = models.DateTimeField(null=True, blank=True)
    # Why and when it was cancelled: the office must give a reason (update_status), and the customer sees it in
    # their notification and in My bookings. A customer's own cancel says so.
    cancel_reason = models.CharField(max_length=300, blank=True, default='')
    cancelled_at = models.DateTimeField(null=True, blank=True)

    # Multi-crew assignment for capacity planning and RBAC data filtering
    assigned_crew = models.ManyToManyField(
        User,
        blank=True,
        related_name='assigned_bookings',
        help_text="Field crew members assigned to this project (supports 1-to-many capacity planning)",
    )

    # Project management fields
    milestones = models.JSONField(
        default=_default_milestones, blank=True,
        help_text="[{id, label, completed, completed_at}]"
    )
    progress_pct = models.PositiveSmallIntegerField(
        default=0,
        help_text="Overall project progress 0-100 set manually by staff"
    )
    staff_notes = models.TextField(blank=True, default='')

    # When the office signed the job off (status became Finished). Set by save() on that change, on
    # every path (booking sign-off, project tracker, Django admin); cleared if the job is reopened.
    # Empty for jobs finished before this field existed and with no sign-off in ProjectHistoryLog
    # (migration 0084 copies those it can): analytics then fall back to scheduled_date.
    finished_at = models.DateTimeField(null=True, blank=True, db_index=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    DONE_STATUSES = ('Finished', 'Completed')   # 'Completed' is the legacy value

    class Meta:
        ordering = ['-scheduled_date']
        # Staff work queues filter by status and sort by visit date (work_queues.py)
        indexes = [models.Index(fields=['status', 'scheduled_date'])]

    def save(self, *args, **kwargs):
        """Stamp finished_at when the job *becomes* done; clear it when a done job is reopened.
        Only a change counts: editing a long-finished job (notes, price) never re-dates it, and a
        booking created as Finished (imports, seed data) gets no made-up date."""
        if self.pk:
            was = type(self).objects.filter(pk=self.pk).values_list('status', flat=True).first()
            done_now, done_before = self.status in self.DONE_STATUSES, was in self.DONE_STATUSES
            changed = None
            if done_now and not done_before and self.finished_at is None:
                self.finished_at, changed = timezone.now(), True
            elif done_before and not done_now and self.finished_at is not None:
                self.finished_at, changed = None, True
            update_fields = kwargs.get('update_fields')
            if changed and update_fields is not None and 'finished_at' not in update_fields:
                kwargs['update_fields'] = [*update_fields, 'finished_at']
        super().save(*args, **kwargs)

    def finish_date(self):
        """The Manila day the job was finished: the sign-off date, else (older jobs) its scheduled date."""
        return timezone.localdate(self.finished_at) if self.finished_at else self.scheduled_date

    def __str__(self):
        return f"{self.service_type} for {self.user.username} on {self.scheduled_date}"


class DesignReview(models.Model):
    """
    One step in agreeing the final design of a booking (design_review.py): the office sends the design
    (after the site visit), the customer approves it or asks for changes, or the office records that the
    customer approved it in person. Append-only: it's the record of what was agreed, and when.
    `snapshot` keeps the design exactly as it was at that step.
    """
    KIND_CHOICES = [
        ('sent',      'Sent to the customer'),
        ('approved',  'Approved by the customer'),
        ('approved_in_person', 'Approved in person (recorded by the office)'),
        ('changes',   'Customer asked for changes'),
    ]
    booking = models.ForeignKey(ServiceBooking, on_delete=models.CASCADE, related_name='design_reviews')
    design = models.ForeignKey(GardenDesign, on_delete=models.SET_NULL, null=True, blank=True, related_name='reviews')
    revision = models.PositiveIntegerField()
    kind = models.CharField(max_length=20, choices=KIND_CHOICES)
    note = models.TextField(blank=True, default='')
    by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='design_reviews')
    snapshot = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at', '-id']

    def __str__(self):
        return f'{self.get_kind_display()}: booking #{self.booking_id}, design #{self.design_id} r{self.revision}'


class ProjectMilestone(models.Model):
    PHASE_CHOICES = [
        ('design_contract',  'Design Finalized & Contract Signed'),
        ('site_prep',        'Site Preparation Complete'),
        ('installation',     'Installation Service (Hardscape/Softscape)'),
        ('final_inspection', 'Final Inspection & Output Uploaded'),
        # Legacy phases kept for backward compatibility
        ('hardscaping',      'Hardscaping'),
        ('softscaping',      'Softscaping'),
        ('cleanup',          'Cleanup & Handover'),
    ]
    ACTIVE_PHASES = ['design_contract', 'site_prep', 'installation', 'final_inspection']

    booking = models.ForeignKey(ServiceBooking, on_delete=models.CASCADE, related_name='project_milestones')
    phase = models.CharField(max_length=20, choices=PHASE_CHOICES)
    completion_pct = models.PositiveSmallIntegerField(default=0)
    notes = models.TextField(blank=True, default='')
    proof_photo_url = models.CharField(
        max_length=500, blank=True, default='',
        help_text="Clock-out proof photo URL bound when phase is marked 100% complete"
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ('booking', 'phase')
        ordering = ['booking', 'phase']

    def __str__(self):
        return f"{self.get_phase_display()} for Booking #{self.booking_id} ({self.completion_pct}%)"


def default_work_days():
    return [0, 1, 2, 3, 4, 5]   # Monday to Saturday


class StaffProfile(models.Model):
    ROLE_CHOICES = [
        ('OFFICE_ADMIN', 'Office Admin'),
        ('FIELD_CREW',   'Field Crew'),
    ]
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='staff_profile')
    role = models.CharField(max_length=20, choices=ROLE_CHOICES, default='OFFICE_ADMIN')
    # Field crew: the phone's last report of its offline outbox (crew_sync.py). Counts and times only.
    sync_at = models.DateTimeField(null=True, blank=True)
    sync_waiting = models.PositiveIntegerField(default=0)
    sync_failed = models.PositiveIntegerField(default=0)
    sync_oldest_at = models.DateTimeField(null=True, blank=True)
    # Field crew: the weekdays they normally work (0 = Monday). A job on another day is a warning, never a block.
    work_days = models.JSONField(default=default_work_days, blank=True)

    def __str__(self):
        return f"{self.user.username} — {self.get_role_display()}"


class CrewTimeOff(models.Model):
    """
    Days a crew member can't work (capstone panel revision 8). Crew mark their own, the office marks anyone's;
    there is no approval step. The office may cancel an entry, with a reason the crew member is told.
    Rules: crew_schedule.py.
    """
    KIND_CHOICES = [('leave', 'Leave'), ('sick', 'Sick'), ('day_off', 'Day off'), ('training', 'Training'),
                    ('other', 'Other')]
    crew = models.ForeignKey(User, on_delete=models.CASCADE, related_name='time_off')
    start = models.DateField()
    end = models.DateField()   # inclusive
    kind = models.CharField(max_length=10, choices=KIND_CHOICES, default='day_off')
    # A half day (one date only): the morning visits (8AM–12PM) or the afternoon ones (1PM–5PM). Blank = whole days.
    PART_CHOICES = [('', 'Whole day'), ('am', 'Morning'), ('pm', 'Afternoon')]
    part = models.CharField(max_length=2, choices=PART_CHOICES, blank=True, default='')
    note = models.CharField(max_length=200, blank=True, default='')   # seen by the office and the crew member
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)
    cancelled_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    cancelled_at = models.DateTimeField(null=True, blank=True)
    cancel_reason = models.CharField(max_length=200, blank=True, default='')

    class Meta:
        ordering = ['start', 'id']
        indexes = [models.Index(fields=['crew', 'end'])]

    def __str__(self):
        return f'{self.crew.username} {self.kind} {self.start}–{self.end}'


class JobDecline(models.Model):
    """A crew member said they can't take an assigned job (panel revision 3); they were taken off it."""
    REASON_CHOICES = [
        ('sick', 'Sick or emergency'), ('other_job', 'Already have another job'),
        ('transport', 'No transport or too far'), ('tools', 'Lacking tools or skills'),
        ('leave', 'Personal leave'), ('other', 'Other'),
    ]
    booking = models.ForeignKey('ServiceBooking', on_delete=models.CASCADE, related_name='declines')
    crew = models.ForeignKey(User, on_delete=models.CASCADE, related_name='job_declines')
    reason = models.CharField(max_length=12, choices=REASON_CHOICES)
    note = models.CharField(max_length=300, blank=True, default='')
    late = models.BooleanField(default=False)   # the visit was today or tomorrow
    time_off = models.ForeignKey(CrewTimeOff, on_delete=models.SET_NULL, null=True, blank=True, related_name='declines')
    created_at = models.DateTimeField(auto_now_add=True)
    reassigned_at = models.DateTimeField(null=True, blank=True)   # the office assigned new crew afterwards

    class Meta:
        ordering = ['-created_at']


class StaffAttendance(models.Model):
    booking = models.ForeignKey(ServiceBooking, on_delete=models.CASCADE, related_name='staff_attendances')
    staff = models.ForeignKey(User, on_delete=models.CASCADE, related_name='field_attendances')
    timestamp_checkin = models.DateTimeField(null=True, blank=True)
    timestamp_checkout = models.DateTimeField(null=True, blank=True)
    gps_lat_checkin = models.FloatField(null=True, blank=True)
    gps_lng_checkin = models.FloatField(null=True, blank=True)
    distance_at_checkin_m = models.FloatField(null=True, blank=True)

    class Meta:
        ordering = ['-timestamp_checkin']

    def __str__(self):
        return f"StaffAttendance: {self.staff.username} at Booking #{self.booking_id}"


class Notification(models.Model):
    """In-app notification; created through notifications.notify() (see that module for the events)."""
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='notifications')
    kind = models.CharField(max_length=30, default='general', db_index=True)
    message = models.TextField()
    link = models.CharField(max_length=300, blank=True, default='')   # in-app path the bell opens
    count = models.PositiveIntegerField(default=1)                     # grouped events ("3 new orders")
    is_read = models.BooleanField(default=False)
    # Not auto_now_add: a grouped notification moves back to the top when another event joins it
    timestamp = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ['-timestamp', '-id']
        indexes = [models.Index(fields=['user', 'is_read', '-timestamp'], name='notif_user_unread')]

    def __str__(self):
        return f"Notification({self.user.username}): {self.message[:60]}"


class PushSubscription(models.Model):
    """A phone or browser that agreed to receive push alerts (Web Push). One row per device."""
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='push_subscriptions')
    endpoint = models.URLField(max_length=1000, unique=True)
    p256dh = models.CharField(max_length=200)
    auth = models.CharField(max_length=100)
    user_agent = models.CharField(max_length=300, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)
    last_sent_at = models.DateTimeField(null=True, blank=True)

    def __str__(self):
        return f"PushSubscription({self.user.username}, {self.endpoint[:40]}…)"


class Order(models.Model):
    STATUS_CHOICES = [
        ('Pending', 'Pending'),
        ('Paid',    'Paid'),
        ('Shipped', 'Shipped'),
        ('Out for Delivery', 'Out for Delivery'),
        ('Delivered', 'Delivered'),
        ('Cancelled', 'Cancelled'),
    ]
    PAYMENT_METHOD_CHOICES = [
        ('online', 'Online Payment (QR Ph / GCash / Maya / Card)'),
        ('cod',    'Cash on Delivery'),
    ]
    PAYMENT_STATUS_CHOICES = [
        ('Pending',  'Pending'),
        ('Paid',     'Paid'),
        ('Expired',  'Expired'),   # online order not paid in time; stock returned
        ('Refunded', 'Refunded'),
    ]
    user             = models.ForeignKey(User, on_delete=models.CASCADE, null=True, blank=True)
    customer_name    = models.CharField(max_length=150)
    customer_email   = models.EmailField()
    customer_phone   = models.CharField(max_length=20, blank=True, default='')
    customer_address = models.TextField()   # readable text of the delivery address (addresses.py formats it)
    # The delivery pin and the structured address (PSGC town / barangay, street, landmark): a snapshot,
    # so editing a saved address later never moves an order already placed
    delivery_lat     = models.FloatField(null=True, blank=True)
    delivery_lng     = models.FloatField(null=True, blank=True)
    address_detail   = models.JSONField(default=dict, blank=True)
    crew_arrived_at  = models.DateTimeField(null=True, blank=True)   # the rider reached the delivery pin
    booking_date     = models.DateField(null=True, blank=True)
    total_price      = models.DecimalField(max_digits=12, decimal_places=2)
    payment_method   = models.CharField(max_length=10, choices=PAYMENT_METHOD_CHOICES, default='online')
    status           = models.CharField(max_length=20, choices=STATUS_CHOICES, default='Pending')
    payment_status   = models.CharField(max_length=20, choices=PAYMENT_STATUS_CHOICES, default='Pending')
    # PayMongo checkout session (cs_...) and payment (pay_...) for online orders
    paymongo_checkout_id = models.CharField(max_length=64, blank=True, default='', db_index=True)
    paymongo_payment_id  = models.CharField(max_length=64, blank=True, default='')
    paid_at          = models.DateTimeField(null=True, blank=True)
    # Lets a guest open their own receipt page without logging in
    receipt_token    = models.CharField(max_length=43, blank=True, default='')
    created_at       = models.DateTimeField(auto_now_add=True)
    # Our own field crew deliver; whoever marks it delivered also collected any COD cash
    delivery_crew    = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='delivery_orders')
    delivered_by     = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='delivered_orders')
    delivered_at     = models.DateTimeField(null=True, blank=True)
    # COD only: set when the crew member hands the cash to the office (see CashHandover)
    cash_handover    = models.ForeignKey('CashHandover', on_delete=models.SET_NULL, null=True, blank=True, related_name='orders')
    refunded_at      = models.DateTimeField(null=True, blank=True)  # when staff marked the online refund done
    # What this order holds in stock (inventory.py): checkout holds its items (reserved), packing takes them off
    # the shelf (packed), a cancel or expiry gives them back (released). 'none' = made outside checkout (demo data,
    # Django admin): it never took stock, so cancelling it gives nothing back.
    STOCK_STATES = [('none', 'Holds no stock'), ('reserved', 'Held, not packed'), ('packed', 'Packed'),
                    ('released', 'Given back')]
    stock_state      = models.CharField(max_length=10, choices=STOCK_STATES, default='none')

    class Meta:
        # Staff work queues filter by status / payment and sort by age (work_queues.py)
        indexes = [
            models.Index(fields=['status', 'created_at']),
            models.Index(fields=['payment_method', 'status']),
        ]

    def __str__(self):
        return f"Order #{self.pk} - {self.customer_name} [{self.status}]"


class OrderItem(models.Model):
    order = models.ForeignKey(Order, related_name='items', on_delete=models.CASCADE)
    item = models.ForeignKey(InventoryItem, on_delete=models.SET_NULL, null=True)
    quantity = models.PositiveIntegerField(default=1)
    price_at_booking = models.DecimalField(max_digits=10, decimal_places=2)

    def __str__(self):
        item_name = self.item.name if self.item else "Deleted Item"
        return f"{self.quantity}x {item_name} (Order #{self.order.pk})"


class Attendance(models.Model):
    staff = models.ForeignKey(User, on_delete=models.CASCADE, related_name='attendances')
    booking = models.ForeignKey(ServiceBooking, on_delete=models.SET_NULL, null=True, blank=True, related_name='attendances')
    clock_in_time = models.DateTimeField(null=True, blank=True)
    clock_out_time = models.DateTimeField(null=True, blank=True)
    clock_in_photo_url = models.ImageField(upload_to='attendance_proofs/', null=True, blank=True)
    clock_out_photo_url = models.ImageField(upload_to='attendance_proofs/', null=True, blank=True)
    latitude = models.FloatField(null=True, blank=True)
    longitude = models.FloatField(null=True, blank=True)
    clock_in_address = models.CharField(max_length=500, null=True, blank=True)
    clock_out_address = models.CharField(max_length=500, null=True, blank=True)
    # A shift the crew member forgot to end, closed by the owner with the real end time (and why)
    closed_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    close_note = models.CharField(max_length=200, blank=True, default='')

    class Meta:
        ordering = ['-clock_in_time']

    @property
    def total_hours(self):
        if self.clock_in_time and self.clock_out_time:
            duration = self.clock_out_time - self.clock_in_time
            return round(duration.total_seconds() / 3600.0, 2)
        return None

    def __str__(self):
        return f"Attendance for {self.staff.username} on {self.clock_in_time}"


# ─────────────────────────────────────────────────────────────────────────────
# Project Tracker pipeline
# ─────────────────────────────────────────────────────────────────────────────

STATUS_PROGRESS_MAP = {
    'PENDING':                  0,
    'CONSULTATION_SCHEDULED':   5,
    'SITE_INSPECTION':         10,
    'QUOTATION_APPROVED':      15,
    'DESIGN_PREPARATION':      20,
    'DESIGN_APPROVED':         25,
    'PROJECT_SCHEDULED':       30,
    'MATERIALS_PREPARATION':   40,
    'PROJECT_STARTED':         50,
    'SITE_PREPARATION':        60,
    'PLANTING':                70,
    'HARDSCAPE_INSTALLATION':  75,
    'LIGHTING_INSTALLATION':   85,
    'DECORATION':              90,
    'FINAL_INSPECTION':        95,
    'COMPLETED':              100,
    'CUSTOMER_FEEDBACK':      100,
}


class ProjectTracker(models.Model):
    STATUS_CHOICES = [
        ('PENDING',                'Pending'),
        ('CONSULTATION_SCHEDULED', 'Consultation Scheduled'),
        ('SITE_INSPECTION',        'Site Inspection'),
        ('QUOTATION_APPROVED',     'Quotation Approved'),
        ('DESIGN_PREPARATION',     'Design Preparation'),
        ('DESIGN_APPROVED',        'Design Approved'),
        ('PROJECT_SCHEDULED',      'Project Scheduled'),
        ('MATERIALS_PREPARATION',  'Materials Preparation'),
        ('PROJECT_STARTED',        'Project Started'),
        ('SITE_PREPARATION',       'Site Preparation'),
        ('PLANTING',               'Planting'),
        ('HARDSCAPE_INSTALLATION', 'Hardscape Installation'),
        ('LIGHTING_INSTALLATION',  'Lighting Installation'),
        ('DECORATION',             'Decoration'),
        ('FINAL_INSPECTION',       'Final Inspection'),
        ('COMPLETED',              'Completed'),
        ('CUSTOMER_FEEDBACK',      'Customer Feedback'),
    ]

    booking = models.OneToOneField(
        ServiceBooking, on_delete=models.CASCADE, related_name='tracker'
    )
    status = models.CharField(
        max_length=30, choices=STATUS_CHOICES, default='PENDING'
    )
    progress_percentage = models.PositiveSmallIntegerField(
        default=0,
        help_text='Auto-computed from status — do not set manually'
    )
    supervisor = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='supervised_projects'
    )
    estimated_end_date = models.DateField(null=True, blank=True)
    # The work estimate (duration.py): {crew_hours, crew_count, low, high} working days. The end date follows it
    # while end_date_source is 'auto'; a date the office types is theirs ('office') until they clear it.
    work_estimate = models.JSONField(null=True, blank=True)
    END_DATE_SOURCES = [('auto', 'From the work estimate'), ('office', 'Set by the office')]
    end_date_source = models.CharField(max_length=6, choices=END_DATE_SOURCES, default='auto')
    total_price = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    remaining_balance = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-updated_at']

    def save(self, *args, **kwargs):
        self.progress_percentage = STATUS_PROGRESS_MAP.get(self.status, 0)
        super().save(*args, **kwargs)

    def __str__(self):
        return (
            f"Tracker#{self.pk} — Booking#{self.booking_id} "
            f"[{self.status} {self.progress_percentage}%]"
        )


class ProjectPaymentRequest(models.Model):
    """
    Staff ask the customer for part of a project's price (e.g. a 50% downpayment).
    The customer pays through a link to our /pay/<token> page, which opens a fresh
    PayMongo checkout each time, so the link itself never expires.
    """
    STATUS_CHOICES = [
        ('PENDING',   'Pending'),
        ('PAID',      'Paid'),
        ('CANCELLED', 'Cancelled'),
    ]
    KIND_CHOICES = [
        ('downpayment', 'Downpayment'),   # contract price × the rate card's downpayment % (billing.py)
        ('balance',     'Balance'),       # what is still owed and not in another open link
        ('other',       'Other'),         # links made before amounts were computed
    ]
    project = models.ForeignKey(ProjectTracker, on_delete=models.CASCADE, related_name='payment_requests')
    kind = models.CharField(max_length=12, choices=KIND_CHOICES, default='other')
    label = models.CharField(max_length=120, default='Downpayment')
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default='PENDING')
    token = models.CharField(max_length=43, unique=True)
    paymongo_checkout_id = models.CharField(max_length=64, blank=True, default='', db_index=True)
    paymongo_payment_id = models.CharField(max_length=64, blank=True, default='')
    paid_at = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.label} ₱{self.amount} for project #{self.project_id} [{self.status}]"


class ProjectHistoryLog(models.Model):
    """
    Immutable append-only audit trail for ProjectTracker pipeline transitions.
    Each status change creates exactly one log entry; updates are blocked at
    the model level via the save() override.
    """
    project = models.ForeignKey(
        ProjectTracker, on_delete=models.CASCADE, related_name='history_logs'
    )
    status_reached = models.CharField(
        max_length=30, choices=ProjectTracker.STATUS_CHOICES
    )
    timestamp = models.DateTimeField(auto_now_add=True)
    trigger_user = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='triggered_project_logs'
    )
    remarks = models.TextField(blank=True, default='')

    class Meta:
        ordering = ['-timestamp']

    def save(self, *args, **kwargs):
        if self.pk is not None:
            raise ValueError(
                "ProjectHistoryLog entries are immutable — updates are not permitted."
            )
        super().save(*args, **kwargs)

    def __str__(self):
        ts = self.timestamp.strftime('%Y-%m-%d %H:%M') if self.timestamp else '—'
        return f"Log#{self.pk} {self.status_reached} @ {ts}"


class ProjectProgressMedia(models.Model):
    PHASE_CHOICES = [
        ('BEFORE', 'Before'),
        ('DURING', 'During'),
        ('AFTER',  'After'),
    ]

    project = models.ForeignKey(
        ProjectTracker, on_delete=models.CASCADE, related_name='progress_media'
    )
    construction_phase = models.CharField(max_length=10, choices=PHASE_CHOICES)
    file_path = models.ImageField(upload_to='project_progress/%Y/%m/')
    uploaded_at = models.DateTimeField(auto_now_add=True)
    uploader = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='uploaded_progress_media'
    )
    description = models.TextField(blank=True, default='')
    location = models.CharField(max_length=255, blank=True, default='')

    class Meta:
        ordering = ['-uploaded_at']

    def __str__(self):
        return (
            f"Media#{self.pk} [{self.construction_phase}] "
            f"Tracker#{self.project_id}"
        )


class PortfolioProject(models.Model):
    """
    A finished landscape job curated for the public Project Hub (portfolio).
    Drafted automatically when an office admin signs a booking off; only
    published once the customer has given consent (see PortfolioConsent).
    """
    STATUS_CHOICES = [
        ('draft',     'Draft'),
        ('published', 'Published'),
        ('archived',  'Archived'),
    ]

    booking = models.OneToOneField(ServiceBooking, on_delete=models.CASCADE, related_name='portfolio')
    title = models.CharField(max_length=120)
    slug = models.SlugField(max_length=140, unique=True)
    summary = models.CharField(max_length=300, blank=True, default='')
    story = models.TextField(blank=True, default='')
    style_tags = models.JSONField(default=list, blank=True, help_text='e.g. ["Tropical", "Low maintenance"]')

    # Public display facts — never the street address or the exact price
    city = models.CharField(max_length=80, blank=True, default='')
    lot_area_sqm = models.FloatField(null=True, blank=True)
    price_band = models.CharField(max_length=40, blank=True, default='')
    started_on = models.DateField(null=True, blank=True)
    completed_on = models.DateField(null=True, blank=True)

    status = models.CharField(max_length=12, choices=STATUS_CHOICES, default='draft')
    is_featured = models.BooleanField(default=False)
    cover = models.ForeignKey('PortfolioMedia', on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    view_count = models.PositiveIntegerField(default=0)
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    published_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-completed_on', '-created_at']

    def __str__(self):
        return f"Portfolio: {self.title} [{self.status}]"


class PortfolioMedia(models.Model):
    KIND_CHOICES = [
        ('before', 'Before'),
        ('during', 'During'),
        ('after',  'After'),
        ('detail', 'Detail'),
        ('render', '3D design render'),  # snapshot of the customer's 3D design, for Design vs Reality
    ]

    project = models.ForeignKey(PortfolioProject, on_delete=models.CASCADE, related_name='media')
    image = models.ImageField(upload_to='portfolio/%Y/%m/')
    kind = models.CharField(max_length=10, choices=KIND_CHOICES, default='after')
    caption = models.CharField(max_length=200, blank=True, default='')
    # Imported crew photos start hidden; the admin chooses what goes public
    is_public = models.BooleanField(default=False)
    # Flagged by the admin; hidden publicly unless the customer allowed house photos
    shows_house = models.BooleanField(default=False)
    sort_order = models.PositiveIntegerField(default=0)
    source = models.OneToOneField(
        ProjectProgressMedia, on_delete=models.SET_NULL, null=True, blank=True, related_name='portfolio_copy',
    )
    uploaded_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['sort_order', 'id']

    def __str__(self):
        return f"PortfolioMedia#{self.pk} [{self.kind}] for {self.project_id}"


class PortfolioConsent(models.Model):
    """The customer's permission to feature their garden (Data Privacy Act, RA 10173)."""
    STATUS_CHOICES = [
        ('pending',   'Awaiting response'),
        ('granted',   'Granted'),
        ('declined',  'Declined'),
        ('withdrawn', 'Withdrawn'),
    ]
    NAME_CHOICES = [
        ('initials',  'First name and last initial'),
        ('anonymous', 'Anonymous'),
    ]

    project = models.OneToOneField(PortfolioProject, on_delete=models.CASCADE, related_name='consent')
    customer = models.ForeignKey(User, on_delete=models.CASCADE, related_name='portfolio_consents')
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default='pending')
    name_display = models.CharField(max_length=10, choices=NAME_CHOICES, default='initials')
    show_house = models.BooleanField(default=True, help_text='Customer allows photos where the house is visible')
    include_review = models.BooleanField(default=True)
    requested_at = models.DateTimeField(auto_now_add=True)
    responded_at = models.DateTimeField(null=True, blank=True)

    def __str__(self):
        return f"Consent[{self.status}] for {self.project_id}"


class BusinessCredential(models.Model):
    """
    A permit, registration, certification or award shown on the public Track
    Record page. Entered by an office admin — nothing here is generated.
    """
    KIND_CHOICES = [
        ('registration',  'Business registration'),
        ('permit',        'Permit / license'),
        ('certification', 'Certification'),
        ('award',         'Award'),
        ('partnership',   'Partnership / membership'),
    ]

    kind = models.CharField(max_length=20, choices=KIND_CHOICES, default='permit')
    title = models.CharField(max_length=150, help_text="e.g. Mayor's Permit, DTI Business Name Registration")
    issuer = models.CharField(max_length=150, blank=True, default='', help_text='e.g. City of Lucena, BIR, DTI')
    reference_no = models.CharField(max_length=80, blank=True, default='')
    show_reference_no = models.BooleanField(default=False)
    issued_on = models.DateField(null=True, blank=True)
    expires_on = models.DateField(null=True, blank=True)
    document = models.FileField(upload_to='credentials/', null=True, blank=True)
    show_document = models.BooleanField(default=False, help_text='Let visitors view the uploaded document')
    is_public = models.BooleanField(default=True)
    sort_order = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['sort_order', 'kind', 'title']

    def __str__(self):
        return f"{self.get_kind_display()}: {self.title}"


class PricingSettings(models.Model):
    """
    The business's rate card (one row). Every estimate — AI Designer, Studio, shop
    delivery — is built from these rates. The defaults are SAMPLE rates: `is_sample`
    stays True until an admin saves real ones, and the admin screen says so.
    """
    # Planting labour per plant, by size class (see layout_engine.PlantSpec.layer)
    planting_tall = models.DecimalField(max_digits=10, decimal_places=2, default=350,
                                        help_text='Trees & palms (2.5 m+), per plant')
    planting_mid = models.DecimalField(max_digits=10, decimal_places=2, default=120,
                                       help_text='Shrubs (0.8–2.5 m), per plant')
    planting_low = models.DecimalField(max_digits=10, decimal_places=2, default=40,
                                       help_text='Flowers & groundcover, per plant')
    install_other = models.DecimalField(max_digits=10, decimal_places=2, default=100,
                                        help_text='Placing stones, furniture and other items, per item')
    # Per square metre of the garden area
    site_prep_per_sqm = models.DecimalField(max_digits=10, decimal_places=2, default=150,
                                            help_text='Clearing, levelling, soil preparation')
    materials_per_sqm = models.DecimalField(max_digits=10, decimal_places=2, default=120,
                                            help_text='Garden soil, compost, mulch (planting beds)')
    turf_per_sqm = models.DecimalField(max_digits=10, decimal_places=2, default=180,
                                       help_text='New lawn: grass sod supplied and laid (the open lawn of a design)')
    compost_per_plant = models.DecimalField(max_digits=10, decimal_places=2, default=40,
                                            help_text='Planting into an existing garden: compost & soil for each planting hole')
    edging_per_m = models.DecimalField(max_digits=10, decimal_places=2, default=0,
                                       help_text='Bed edging supplied and laid round the beds of a lawn garden, per metre '
                                                 '(an upgrade the customer may add). 0 = not offered')
    # Per project
    mobilization_fee = models.DecimalField(max_digits=10, decimal_places=2, default=1500,
                                           help_text='Crew transport & delivery within the service area')
    service_area = models.CharField(max_length=200, blank=True, default='Lucena City and nearby towns')
    design_fee_percent = models.DecimalField(max_digits=5, decimal_places=2, default=10,
                                             help_text='Design & project management, % of the subtotal')
    minimum_project = models.DecimalField(max_digits=12, decimal_places=2, default=15000)
    estimate_range_percent = models.DecimalField(max_digits=5, decimal_places=2, default=10,
                                                 help_text='Estimates are shown as ± this %')
    # The downpayment is computed from this, never typed (billing.py); asked for when a booking is confirmed
    downpayment_percent = models.DecimalField(max_digits=5, decimal_places=2, default=50,
                                              help_text='Downpayment asked when a booking is confirmed, % of the contract price')
    vat_registered = models.BooleanField(default=False)
    vat_percent = models.DecimalField(max_digits=5, decimal_places=2, default=12)
    # Work rates: crew-hours per unit of work, for the project length (duration.py, panel revision 4).
    # Sample figures for a residential crew, like the prices above, until the owner saves their own.
    hours_tall = models.DecimalField(max_digits=6, decimal_places=2, default=Decimal('1.5'), help_text='Crew-hours per tree or palm planted')
    hours_mid = models.DecimalField(max_digits=6, decimal_places=2, default=Decimal('0.4'), help_text='Crew-hours per shrub')
    hours_low = models.DecimalField(max_digits=6, decimal_places=2, default=Decimal('0.1'), help_text='Crew-hours per flower or low plant')
    hours_groundcover_per_sqm = models.DecimalField(max_digits=6, decimal_places=2, default=Decimal('0.25'),
                                                    help_text='Crew-hours per m² of groundcover planted')
    hours_other = models.DecimalField(max_digits=6, decimal_places=2, default=Decimal('0.5'),
                                      help_text='Crew-hours per boulder, bench or other feature placed (small stones: a fifth)')
    hours_prep_per_sqm = models.DecimalField(max_digits=6, decimal_places=2, default=Decimal('0.12'),
                                             help_text='Crew-hours per m² of site preparation')
    hours_beds_per_sqm = models.DecimalField(max_digits=6, decimal_places=2, default=Decimal('0.2'),
                                             help_text='Crew-hours per m² of bed soil, compost and mulch')
    hours_turf_per_sqm = models.DecimalField(max_digits=6, decimal_places=2, default=Decimal('0.08'),
                                             help_text='Crew-hours per m² of sod laid')
    hours_edging_per_m = models.DecimalField(max_digits=6, decimal_places=2, default=Decimal('0.2'),
                                             help_text='Crew-hours per metre of bed edging')
    productive_hours_per_day = models.DecimalField(max_digits=4, decimal_places=2, default=Decimal('6.5'),
                                                   help_text='Hours a crew member actually works on site in a day (of 8)')
    # Shop
    shipping_fee = models.DecimalField(max_digits=10, decimal_places=2, default=150,
                                       help_text='Flat delivery fee per shop order')
    cod_max_amount = models.DecimalField(max_digits=12, decimal_places=2, default=5000,
                                         help_text='Largest order total allowed as Cash on Delivery (0 = no limit)')

    is_sample = models.BooleanField(default=True, help_text='True until an admin saves real rates')
    updated_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'pricing settings'
        verbose_name_plural = 'pricing settings'

    def __str__(self):
        return 'Rate card' + (' (sample rates)' if self.is_sample else '')

    @classmethod
    def current(cls):
        obj, created = cls.objects.get_or_create(pk=1)
        if created:
            obj.refresh_from_db()  # defaults are plain numbers until read back as Decimals
        return obj


class LayoutGenerationLog(models.Model):
    """
    One AI Designer request: did Gemini answer, or did the smart layout engine
    cover for it? Feeds the admin "AI Designer health" view.
    """
    AI_STATUS_CHOICES = [
        ('ok',          'AI design generated'),
        ('cached',      'Served from cache'),
        ('error',       'AI failed — smart layouts used'),
        ('quota',       'Gemini daily limit reached — smart layouts used'),
        ('unavailable', 'AI paused after recent failures — smart layouts used'),
        ('user_quota',  "Customer's daily AI designs used — smart layouts used"),
        ('disabled',    'AI off (engine-only mode or no API key)'),
    ]

    user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    ai_status = models.CharField(max_length=12, choices=AI_STATUS_CHOICES)
    zone_scan = models.CharField(max_length=16, blank=True, default='')  # ok / none / failed / customer
    adjustments = models.PositiveSmallIntegerField(default=0)            # repair notes on the AI design
    duration_ms = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"Layout run {self.ai_status} ({self.duration_ms} ms)"


class FunnelEvent(models.Model):
    """
    One step of the guest 3D Studio → sign-up funnel, counted once per browser
    session. Anonymous by design: a random session id, no IP or personal data.
    """
    EVENT_CHOICES = [
        ('studio_opened',      'Opened the free 3D Studio'),
        ('first_item_placed',  'Placed a first item'),
        ('ai_teaser_clicked',  'Clicked "Let AI design it"'),
        ('save_clicked',       'Tried to save / photo / checkout'),
        ('account_created',    'Created an account from the Studio'),
        ('signed_in',          'Signed in from the Studio'),
    ]

    name = models.CharField(max_length=30, choices=EVENT_CHOICES)
    session_id = models.CharField(max_length=40)
    user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ('session_id', 'name')
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.name} [{self.session_id[:8]}]"


class ReviewModeration(models.Model):
    """
    Office moderation shared by service and product reviews. `is_public` stays the
    customer's own choice; staff can hide a public review but never publish a private one.
    """
    is_hidden = models.BooleanField(default=False, help_text='Hidden by an office admin (spam, abuse, personal data)')
    is_featured = models.BooleanField(default=False, help_text='Pinned to the landing page carousel')
    reply = models.TextField(blank=True, default='', help_text='Public response from the business')
    replied_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        abstract = True


class ServiceReview(ReviewModeration):
    booking = models.OneToOneField(
        ServiceBooking, on_delete=models.CASCADE, related_name='review'
    )
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='reviews')
    rating = models.PositiveSmallIntegerField(
        validators=[MinValueValidator(1), MaxValueValidator(5)]
    )
    comment = models.TextField(blank=True, default='')
    is_public = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"Review by {self.user.username} for Booking #{self.booking_id} ({self.rating}★)"


class ProductReview(ReviewModeration):
    """Customer review of one purchased product, allowed once the order is Delivered."""
    # One review per purchased line — buying the same product again allows a new review
    order_item = models.OneToOneField(
        OrderItem, on_delete=models.CASCADE, related_name='review'
    )
    # Denormalized from order_item.item so product ratings can be aggregated directly
    product = models.ForeignKey(
        InventoryItem, on_delete=models.SET_NULL, null=True, related_name='reviews'
    )
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='product_reviews')
    rating = models.PositiveSmallIntegerField(
        validators=[MinValueValidator(1), MaxValueValidator(5)]
    )
    comment = models.TextField(blank=True, default='')
    is_public = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        product_name = self.product.name if self.product else "Deleted Item"
        return f"Review by {self.user.username} for {product_name} ({self.rating}★)"


class CashHandover(models.Model):
    """
    Cash on delivery money a crew member handed to the office. The orders it covers point at it
    (Order.cash_handover); a delivered COD order with no handover is cash still with the crew.
    """
    crew = models.ForeignKey(User, on_delete=models.PROTECT, related_name='cash_handovers')
    received_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    expected = models.DecimalField(max_digits=12, decimal_places=2)   # sum of the orders' totals
    counted = models.DecimalField(max_digits=12, decimal_places=2)    # what the office actually counted
    note = models.CharField(max_length=300, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    @property
    def difference(self):
        return self.counted - self.expected

    def __str__(self):
        return f'Cash from {self.crew.username}: ₱{self.counted:,.2f}'


class CrewLocation(models.Model):
    """
    Where a field crew member's phone was, sent every ~45 s while they are on shift (clocked in, or out
    on a delivery) and the crew app is open — for the office's live map (crew_location.py). Kept 30 days.
    """
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='locations')
    lat = models.FloatField()
    lng = models.FloatField()
    accuracy_m = models.FloatField(null=True, blank=True)
    recorded_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ['-recorded_at']
        indexes = [models.Index(fields=['user', '-recorded_at'])]


class AccountProfile(models.Model):
    """What an account holds beyond Django's User (account.py, /api/me/): the person's own mobile number,
    used to fill in checkout and bookings. One row per user, made on first use."""
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='account_profile')
    phone = models.CharField(max_length=20, blank=True, default='')   # PH mobile, stored as 09XXXXXXXXX
    # The customer closed the account (account_privacy.py): personal details erased, business records kept.
    # The owner sees these under User accounts → Closed; they can't be edited, re-activated or deleted.
    closed_at = models.DateTimeField(null=True, blank=True)
    # "Sign out everywhere" (signout.py): every login token carries this number; raising it ends them all
    session_version = models.PositiveIntegerField(default=0)
    signed_out_everywhere_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f'Profile of {self.user}'


class SavedAddress(models.Model):
    """A customer's address book entry (Quezon Province only, always with a map pin; see addresses.py)."""
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='saved_addresses')
    label = models.CharField(max_length=40, default='Home')            # Home, Work, Lola's house…
    contact_name = models.CharField(max_length=150, blank=True, default='')
    contact_phone = models.CharField(max_length=20, blank=True, default='')
    city_code = models.CharField(max_length=12)                        # PSGC city / municipality
    barangay_code = models.CharField(max_length=12)                    # PSGC barangay
    street = models.CharField(max_length=200)                          # house no., street, purok / sitio
    landmark = models.CharField(max_length=200, blank=True, default='')
    lat = models.FloatField()
    lng = models.FloatField()
    is_default = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-is_default', '-updated_at']

    def __str__(self):
        return f'{self.user} · {self.label}'


class SavedCart(models.Model):
    """A customer's shop cart, kept on the server so it follows them between phone and laptop (cart.py).
    Only product ids and quantities: prices and stock always come from the catalog."""
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='saved_cart')
    items = models.JSONField(default=list, blank=True)   # [{"id": <InventoryItem id>, "quantity": n}, …]
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f'{self.user} · {len(self.items)} line(s)'


class BusinessProfile(models.Model):
    """The business's public details (site footer, emails). One row, edited by the owner."""
    name = models.CharField(max_length=80, default='Garden Studio')
    tagline = models.CharField(max_length=160, blank=True, default='Design your garden in 3D, then let our own crew build it.')
    founded_year = models.PositiveSmallIntegerField(null=True, blank=True)
    phone = models.CharField(max_length=30, blank=True, default='')
    email = models.EmailField(blank=True, default='')
    address = models.CharField(max_length=200, blank=True, default='')
    service_area = models.CharField(max_length=160, blank=True, default='Quezon Province and nearby areas')
    # Where the crew set out from (nursery / yard): the start of the suggested stop order. Staff only.
    base_lat = models.FloatField(null=True, blank=True)
    base_lng = models.FloatField(null=True, blank=True)
    facebook = models.URLField(blank=True, default='')
    instagram = models.URLField(blank=True, default='')
    tiktok = models.URLField(blank=True, default='')
    # Minimum notice for a booking: a customer can book at the earliest today + this many days (Manila day).
    # 0 = same day. Checked in ServiceBookingSerializer.validate_scheduled_date; the office's Reschedule ignores it.
    MAX_LEAD_DAYS = 60
    min_lead_days = models.PositiveSmallIntegerField(default=2, validators=[MaxValueValidator(MAX_LEAD_DAYS)],
                                                     help_text="Minimum days' notice for a customer booking (0 = same day)")
    updated_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return self.name

    def earliest_booking_date(self):
        """The first day a customer may book: today in Manila plus the minimum notice."""
        import datetime
        return timezone.localdate() + datetime.timedelta(days=self.min_lead_days)

    @classmethod
    def current(cls):
        return cls.objects.get_or_create(pk=1)[0]


class ActivityLog(models.Model):
    """
    Who changed what, for the decisions an owner wants to be able to check later: prices, stock,
    refunds and cancellations, cash received, staff roles and business settings. Written by
    activity.record(); never edited.
    """
    AREAS = [('money', 'Money'), ('stock', 'Prices & stock'), ('people', 'People'), ('work', 'Orders & jobs'),
             ('settings', 'Settings')]
    actor = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    area = models.CharField(max_length=10, choices=AREAS, db_index=True)
    action = models.CharField(max_length=40)
    summary = models.CharField(max_length=300)
    link = models.CharField(max_length=200, blank=True, default='')
    details = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ['-created_at', '-id']

    def __str__(self):
        return self.summary


class ProjectPayment(models.Model):
    """
    Money received on a project, one row per payment: online through a payment request, or
    recorded by the office (cash, bank transfer, a direct GCash/Maya transfer). The reports and
    "money received" read these rows; the project's remaining_balance is lowered at the same time.
    """
    METHODS = [('online', 'Online (PayMongo)'), ('cash', 'Cash'), ('bank', 'Bank transfer'),
               ('ewallet', 'GCash / Maya transfer'), ('other', 'Other')]
    project = models.ForeignKey(ProjectTracker, on_delete=models.CASCADE, related_name='payments')
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    method = models.CharField(max_length=10, choices=METHODS, default='cash')
    request = models.OneToOneField(ProjectPaymentRequest, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name='payment')
    received_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    note = models.CharField(max_length=300, blank=True, default='')
    paid_at = models.DateTimeField(db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-paid_at']

    def __str__(self):
        return f'₱{self.amount:,.2f} on project #{self.project_id} ({self.method})'


class IdempotentRequest(models.Model):
    """One crew action, by its Idempotency-Key, so a retried request is done once (offline.py)."""
    key = models.CharField(max_length=64, unique=True)
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='+')
    method = models.CharField(max_length=8)
    path = models.CharField(max_length=255)
    status_code = models.PositiveSmallIntegerField(default=0)   # 0 = still being processed
    content_type = models.CharField(max_length=100, blank=True, default='')
    body = models.TextField(blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    def __str__(self):
        return f'{self.method} {self.path} [{self.key[:8]}…]'


class PrivacyConsent(models.Model):
    """
    A customer agreed to the privacy notice (Data Privacy Act, RA 10173): which version and when,
    so the business can show that consent was given. Written at sign-up; never edited.
    """
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='privacy_consents')
    policy_version = models.CharField(max_length=20)
    accepted_at = models.DateTimeField(auto_now_add=True)
    source = models.CharField(max_length=20, default='sign_up')

    class Meta:
        ordering = ['-accepted_at']

    def __str__(self):
        return f'{self.user_id} accepted privacy notice {self.policy_version}'


class DesignShare(models.Model):
    """A public link to one saved design (/d/<token>), made by the design's owner so they can send it
    to family on Messenger etc. Anyone with the link sees a view-only copy (share.py strips the yard
    photo, photo pins, notes and who made it). Stopping the share sets revoked_at; the link then 404s."""
    design = models.ForeignKey(GardenDesign, on_delete=models.CASCADE, related_name='shares')
    created_by = models.ForeignKey(User, on_delete=models.CASCADE, related_name='design_shares')
    token = models.CharField(max_length=24, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    view_count = models.PositiveIntegerField(default=0)   # opens by anyone but the owner

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f'Share {self.token} of design #{self.design_id}{" (stopped)" if self.revoked_at else ""}'


class UploadedModel(models.Model):
    """A 3D model (.glb) uploaded by the office from the Inventory page (model_uploads.py).

    The file lives under `file_name` (always "<name>-<6 hex>.glb", so it never clashes with a model
    bundled with the frontend) in Cloudflare R2 or, when R2 isn't set up, in MEDIA_ROOT/models/. An InventoryItem uses it by putting that same
    name in its model_file, exactly like a bundled model.
    """
    CATEGORY_CHOICES = InventoryItem.CATEGORY_CHOICES
    label = models.CharField(max_length=80)
    category = models.CharField(max_length=20, choices=CATEGORY_CHOICES, default='plant')
    file_name = models.CharField(max_length=100, unique=True)
    size_bytes = models.PositiveIntegerField()
    # Where the file is: this server's disk (media/models/) or Cloudflare R2 (models/<file_name>, r2.py)
    STORAGE_CHOICES = [('server', 'This server'), ('r2', 'Cloudflare R2')]
    storage = models.CharField(max_length=10, choices=STORAGE_CHOICES, default='server')
    uploaded_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['category', 'label']

    def __str__(self):
        return f'{self.label} ({self.file_name})'
