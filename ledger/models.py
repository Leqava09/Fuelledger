from django.conf import settings
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models.signals import post_delete
from django.dispatch import receiver
from django.utils.text import slugify
from uuid import uuid4


SHIFT_LABEL_MAX_LENGTH = 60


SITE_FORM_PERMISSION_CHOICES = [
	("book-in-fuel", "Book IN Fuel"),
	("tank-reading", "Tank Reading"),
	("mechanical-readings", "Mechanical Readings"),
	("electronic-readings", "Electronic Readings"),
	("cash-up", "Cash Up"),
]


def default_site_form_permissions():
	return [permission for permission, _ in SITE_FORM_PERMISSION_CHOICES]


class Site(models.Model):
	SHIFT_COUNT_CHOICES = [
		(1, "1"),
		(2, "2"),
		(3, "3"),
	]

	name = models.CharField(max_length=120, unique=True, verbose_name="Site Name")
	slug = models.SlugField(max_length=140, unique=True, blank=True)
	currency = models.CharField(max_length=5, blank=True, default="", verbose_name="Currency")
	image = models.ImageField(upload_to="site_images/", blank=True, null=True, verbose_name="Site picture")
	address = models.TextField(blank=True, verbose_name="Address")
	contact_number = models.CharField(max_length=30, blank=True, verbose_name="Contact Number")
	contact_email = models.EmailField(blank=True)
	manager_name = models.CharField(max_length=120, blank=True)
	shift_count = models.PositiveSmallIntegerField(
		choices=SHIFT_COUNT_CHOICES,
		default=1,
		verbose_name="Amount of shifts",
	)
	use_tank_readings = models.BooleanField(default=True, verbose_name="Tank Reading")
	use_fuel_sales = models.BooleanField(default=True, verbose_name="Fuel Sales")
	use_mechanical_readings = models.BooleanField(default=True, verbose_name="Mechanical Readings")
	use_electronic_readings = models.BooleanField(default=True, verbose_name="Electronic Readings")
	use_airtime = models.BooleanField(default=True, verbose_name="Airtime")
	report_nozzle_mapping = models.JSONField(default=dict, blank=True)
	report_product_mapping = models.JSONField(default=dict, blank=True)
	report_tank_mapping = models.JSONField(default=dict, blank=True)
	is_active = models.BooleanField(default=True)
	created_at = models.DateTimeField(auto_now_add=True)

	class Meta:
		ordering = ["name"]

	def save(self, *args, **kwargs):
		if not self.slug:
			base_slug = slugify(self.name) or "site"
			self.slug = base_slug
			suffix = 2
			while Site.objects.filter(slug=self.slug).exclude(pk=self.pk).exists():
				self.slug = f"{base_slug}-{suffix}"
				suffix += 1
		super().save(*args, **kwargs)

	def __str__(self):
		return self.name

	def get_shift_names(self):
		return {
			1: ("Day",),
			2: ("Day", "Night"),
			3: ("Morning", "Afternoon", "Evening"),
		}[self.shift_count]


class CashUpAdditional(models.Model):
	site = models.ForeignKey(Site, on_delete=models.CASCADE, related_name="cash_up_additional_fields")
	additional_field = models.CharField(max_length=30, verbose_name="Cash up additional")

	def __str__(self):
		return self.additional_field


class Tank(models.Model):
	site = models.ForeignKey(Site, on_delete=models.CASCADE, related_name="tanks")
	name = models.CharField(max_length=70, help_text="For example: Tank 1")
	product = models.CharField(max_length=90, help_text="For example: Diesel")
	capacity_litres = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True, verbose_name="Tank capacity (L)")
	import_to_pos = models.BooleanField(default=True, verbose_name="Import Tank into POS")

	class Meta:
		ordering = ["name"]
		constraints = [
			models.UniqueConstraint(fields=["site", "name"], name="unique_tank_name_per_site"),
			models.CheckConstraint(
				condition=models.Q(capacity_litres__isnull=True) | models.Q(capacity_litres__gt=0),
				name="tank_capacity_positive",
			),
		]

	def clean(self):
		if self.capacity_litres is not None and self.capacity_litres <= 0:
			raise ValidationError({"capacity_litres": "Tank capacity must be greater than zero."})

	def __str__(self):
		display_name = self.name if self.name.casefold().startswith("tank ") else f"Tank {self.name}"
		return f"{display_name} - {self.product}"


class Nozzle(models.Model):
	tank = models.ForeignKey(Tank, on_delete=models.CASCADE, related_name="nozzles")
	name = models.CharField(max_length=60, help_text="For example: Nozzle 1")

	class Meta:
		ordering = ["name"]
		constraints = [
			models.UniqueConstraint(fields=["tank", "name"], name="unique_nozzle_name_per_tank"),
		]

	def __str__(self):
		return self.name


class SpeedPoint(models.Model):
	site = models.ForeignKey(Site, on_delete=models.CASCADE, related_name="speed_points")
	point_id = models.CharField(max_length=10, verbose_name="EFT no/ID")
	serial_number = models.CharField(max_length=30, verbose_name="EFT Serial No")

	class Meta:
		ordering = ["point_id"]
		constraints = [
			models.UniqueConstraint(fields=["site", "point_id"], name="unique_speed_point_id_per_site"),
			models.UniqueConstraint(fields=["site", "serial_number"], name="unique_speed_point_serial_per_site"),
		]

	def __str__(self):
		return self.point_id


class ManualShopPoint(models.Model):
	site = models.ForeignKey(Site, on_delete=models.CASCADE, related_name="manual_shop_points")
	point_id = models.CharField(max_length=10, verbose_name="Card Machine no/ID")
	serial_number = models.CharField(max_length=30, verbose_name="Card Machine Serial No")

	class Meta:
		ordering = ["point_id"]
		verbose_name = "Card Machine"
		verbose_name_plural = "Card Machines"
		constraints = [
			models.UniqueConstraint(fields=["site", "point_id"], name="unique_manual_shop_point_id_per_site"),
			models.UniqueConstraint(fields=["site", "serial_number"], name="unique_manual_shop_serial_per_site"),
		]

	def __str__(self):
		return self.point_id


class FuelBooking(models.Model):
	MAX_DELIVERIES_PER_SHIFT = 5
	DELIVERY_NUMBER_CHOICES = [(number, str(number)) for number in range(1, MAX_DELIVERIES_PER_SHIFT + 1)]

	site = models.ForeignKey(Site, on_delete=models.PROTECT, related_name="fuel_bookings")
	tank = models.ForeignKey(Tank, on_delete=models.PROTECT, related_name="fuel_bookings")
	business_date = models.DateField()
	shift_label = models.CharField(max_length=SHIFT_LABEL_MAX_LENGTH)
	delivery_number = models.PositiveSmallIntegerField(default=1, choices=DELIVERY_NUMBER_CHOICES)
	truck_reference = models.CharField(max_length=50, blank=True, verbose_name="Truck / delivery reference")
	qty_litres = models.DecimalField(max_digits=12, decimal_places=2, verbose_name="Qty L booked in")
	created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="fuel_bookings")
	created_at = models.DateTimeField(auto_now_add=True)
	updated_at = models.DateTimeField(auto_now=True)

	class Meta:
		ordering = ["-business_date", "shift_label", "delivery_number", "tank__name"]
		constraints = [
			models.UniqueConstraint(fields=["site", "tank", "business_date", "shift_label", "delivery_number"], name="unique_fuel_booking_per_delivery_tank"),
			models.CheckConstraint(
				condition=models.Q(delivery_number__gte=1, delivery_number__lte=5),
				name="fuel_booking_delivery_number_range",
			),
			models.CheckConstraint(
				condition=models.Q(qty_litres__gt=0),
				name="fuel_booking_positive_quantity",
			),
		]

	def clean(self):
		if self.site_id and self.tank_id and self.tank.site_id != self.site_id:
			raise ValidationError({"tank": "The selected tank must belong to this site."})
		if self.site_id and self.shift_label not in self.site.get_shift_names():
			raise ValidationError({"shift_label": "Select a shift configured for this site."})
		if self.qty_litres is not None and self.qty_litres <= 0:
			raise ValidationError({"qty_litres": "Enter a quantity greater than zero."})
		if not 1 <= self.delivery_number <= self.MAX_DELIVERIES_PER_SHIFT:
			raise ValidationError({"delivery_number": "Delivery number must be between 1 and 5."})

	def __str__(self):
		return f"{self.site} / {self.business_date} / {self.shift_label} / Delivery {self.delivery_number} / {self.tank}"


class FuelTransfer(models.Model):
	site = models.ForeignKey(Site, on_delete=models.PROTECT, related_name="fuel_transfers")
	from_tank = models.ForeignKey(Tank, on_delete=models.PROTECT, related_name="fuel_transfers_from")
	to_tank = models.ForeignKey(Tank, on_delete=models.PROTECT, related_name="fuel_transfers_to")
	business_date = models.DateField()
	shift_label = models.CharField(max_length=SHIFT_LABEL_MAX_LENGTH)
	amount_litres = models.DecimalField(max_digits=11, decimal_places=2, verbose_name="Amount (L)")
	created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="fuel_transfers_created")
	created_at = models.DateTimeField(auto_now_add=True)

	class Meta:
		ordering = ["-business_date", "shift_label", "created_at"]
		constraints = [
			models.CheckConstraint(
				condition=models.Q(amount_litres__gt=0),
				name="fuel_transfer_positive_amount",
			),
			models.CheckConstraint(
				condition=~models.Q(from_tank=models.F("to_tank")),
				name="fuel_transfer_distinct_tanks",
			),
		]

	def clean(self):
		if self.site_id and self.shift_label not in self.site.get_shift_names():
			raise ValidationError({"shift_label": "Select a shift configured for this site."})
		if self.amount_litres is not None and self.amount_litres <= 0:
			raise ValidationError({"amount_litres": "Enter an amount greater than zero."})
		if self.site_id and self.from_tank_id and self.from_tank.site_id != self.site_id:
			raise ValidationError({"from_tank": "The selected tank must belong to this site."})
		if self.site_id and self.to_tank_id and self.to_tank.site_id != self.site_id:
			raise ValidationError({"to_tank": "The selected tank must belong to this site."})
		if self.from_tank_id and self.to_tank_id and self.from_tank_id == self.to_tank_id:
			raise ValidationError({"to_tank": "Choose a different destination tank."})
		if self.from_tank_id and self.to_tank_id and self.from_tank.product.strip().casefold() != self.to_tank.product.strip().casefold():
			raise ValidationError({"to_tank": "Fuel can only be transferred between tanks containing the same product."})

	def __str__(self):
		return f"{self.site} / {self.business_date} / {self.shift_label} / {self.from_tank} to {self.to_tank} / {self.amount_litres} L"


class UserProfile(models.Model):
	class Role(models.TextChoices):
		HQ = "HQ", "HQ"
		SITE = "SITE", "Site"

	user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="fuel_profile")
	role = models.CharField(max_length=4, choices=Role.choices, default=Role.SITE)
	site = models.ForeignKey(Site, on_delete=models.PROTECT, null=True, blank=True, related_name="users")
	phone_number = models.CharField(max_length=30, blank=True, default="", verbose_name="Phone number")
	can_configure = models.BooleanField(default=False, verbose_name="Can configure cash-up fields")
	can_manage_users = models.BooleanField(default=False, verbose_name="Can manage site users and groups")
	form_permissions = models.JSONField(default=default_site_form_permissions, blank=True)
	last_activity_at = models.DateTimeField(null=True, blank=True, editable=False)

	def clean(self):
		if self.role == self.Role.SITE and self.site_id is None:
			raise ValidationError({"site": "A site user must be assigned to a site."})
		if self.role == self.Role.HQ and self.site_id is not None:
			raise ValidationError({"site": "HQ users are not assigned to a single site."})

	def __str__(self):
		return f"{self.user} ({self.get_role_display()})"


class CashUpForm(models.Model):
	site = models.OneToOneField(Site, on_delete=models.CASCADE, related_name="cash_up_form")
	name = models.CharField(max_length=120, default="Shift cash-up")
	version = models.PositiveIntegerField(default=1)
	updated_at = models.DateTimeField(auto_now=True)

	class Meta:
		ordering = ["site__name"]

	def __str__(self):
		return f"{self.site}: {self.name}"


class CashUpField(models.Model):
	class FieldType(models.TextChoices):
		TEXT = "text", "Short text"
		NUMBER = "number", "Number"
		MONEY = "money", "Money"
		SELECT = "select", "Choice list"
		CHECKBOX = "checkbox", "Yes / no"
		CALCULATED = "calculated", "Calculated"

	form = models.ForeignKey(CashUpForm, on_delete=models.CASCADE, related_name="fields")
	section = models.CharField(max_length=80, default="Cash-up")
	label = models.CharField(max_length=120)
	key = models.SlugField(max_length=140)
	field_type = models.CharField(max_length=12, choices=FieldType.choices, default=FieldType.MONEY)
	required = models.BooleanField(default=False)
	choices = models.JSONField(default=list, blank=True)
	formula = models.CharField(max_length=300, blank=True)
	position = models.PositiveSmallIntegerField(default=0)

	class Meta:
		ordering = ["section", "position", "id"]
		constraints = [
			models.UniqueConstraint(fields=["form", "key"], name="unique_cashup_field_key_per_form"),
		]

	def clean(self):
		if self.field_type == self.FieldType.CALCULATED and not self.formula:
			raise ValidationError({"formula": "Calculated fields need a formula."})
		if self.field_type == self.FieldType.SELECT and not self.choices:
			raise ValidationError({"choices": "Choice lists need at least one option."})
		if self.field_type != self.FieldType.CALCULATED and self.formula:
			raise ValidationError({"formula": "Only calculated fields can have a formula."})

	def save(self, *args, **kwargs):
		if not self.key:
			base_key = slugify(self.label).replace("-", "_") or "field"
			self.key = base_key
			suffix = 2
			while CashUpField.objects.filter(form=self.form, key=self.key).exclude(pk=self.pk).exists():
				self.key = f"{base_key}_{suffix}"
				suffix += 1
		super().save(*args, **kwargs)

	def __str__(self):
		return self.label


class ShiftEntry(models.Model):
	class Status(models.TextChoices):
		SUBMITTED = "submitted", "Submitted"

	site = models.ForeignKey(Site, on_delete=models.PROTECT, related_name="shift_entries")
	form = models.ForeignKey(CashUpForm, on_delete=models.PROTECT, related_name="entries")
	business_date = models.DateField()
	shift_label = models.CharField(max_length=SHIFT_LABEL_MAX_LENGTH)
	created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="fuel_shift_entries")
	status = models.CharField(max_length=12, choices=Status.choices, default=Status.SUBMITTED)
	values = models.JSONField(default=dict)
	schema_snapshot = models.JSONField(default=list)
	created_at = models.DateTimeField(auto_now_add=True)

	class Meta:
		ordering = ["-business_date", "-created_at"]
		constraints = [
			models.UniqueConstraint(fields=["site", "business_date", "shift_label"], name="unique_site_date_shift_label"),
		]

	def clean(self):
		if self.site_id and self.form_id and self.site_id != self.form.site_id:
			raise ValidationError({"form": "The cash-up form must belong to the selected site."})

	def __str__(self):
		return f"{self.site} / {self.business_date} / {self.shift_label}"


class CashUpShiftRecord(models.Model):
	site = models.ForeignKey(Site, on_delete=models.PROTECT, related_name="cash_up_records")
	business_date = models.DateField()
	shift_label = models.CharField(max_length=SHIFT_LABEL_MAX_LENGTH)
	created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="cash_up_records_created")
	values = models.JSONField(default=dict, blank=True)
	created_at = models.DateTimeField(auto_now_add=True)
	updated_at = models.DateTimeField(auto_now=True)

	class Meta:
		ordering = ["-business_date", "shift_label"]
		constraints = [
			models.UniqueConstraint(fields=["site", "business_date", "shift_label"], name="unique_cashup_record_per_site_shift"),
		]

	def clean(self):
		if self.site_id and self.shift_label not in self.site.get_shift_names():
			raise ValidationError({"shift_label": "Select a shift configured for this site."})

	def __str__(self):
		return f"{self.site} / {self.business_date} / {self.shift_label}"


def pos_report_upload_path(instance, filename):
	return f"pos_reports/{instance.site_id}/{instance.business_date.isoformat()}/{uuid4().hex}.pdf"


class POSReportAttachment(models.Model):
	site = models.ForeignKey(Site, on_delete=models.CASCADE, related_name="pos_report_attachments")
	business_date = models.DateField()
	shift_label = models.CharField(max_length=SHIFT_LABEL_MAX_LENGTH)
	pdf = models.FileField(upload_to=pos_report_upload_path, blank=True)
	uploaded_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="pos_reports_uploaded")
	uploaded_at = models.DateTimeField(auto_now_add=True)
	imported_at = models.DateTimeField(null=True, blank=True)

	class Meta:
		ordering = ["-uploaded_at"]
		indexes = [
			models.Index(fields=["site", "business_date"], name="pos_report_site_date_idx"),
		]

	def clean(self):
		if self.site_id and self.shift_label not in self.site.get_shift_names():
			raise ValidationError({"shift_label": "Select a shift configured for this site."})

	def __str__(self):
		return f"{self.site} / {self.business_date} / {self.shift_label}"


class POSShiftSequenceAlert(models.Model):
	site = models.ForeignKey(Site, on_delete=models.CASCADE, related_name="pos_shift_sequence_alerts")
	cash_up_record = models.ForeignKey(CashUpShiftRecord, on_delete=models.CASCADE, related_name="pos_shift_sequence_alerts")
	previous_number = models.CharField(max_length=30, blank=True)
	expected_number = models.CharField(max_length=30, blank=True)
	entered_number = models.CharField(max_length=30, blank=True)
	flagged_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="pos_shift_sequence_alerts_flagged")
	approved = models.BooleanField(default=False)
	approved_by = models.ForeignKey(
		settings.AUTH_USER_MODEL,
		null=True,
		blank=True,
		on_delete=models.SET_NULL,
		related_name="pos_shift_sequence_alerts_approved",
	)
	created_at = models.DateTimeField(auto_now_add=True)
	approved_at = models.DateTimeField(null=True, blank=True)

	class Meta:
		ordering = ["-created_at"]
		constraints = [
			models.UniqueConstraint(fields=["cash_up_record"], name="unique_pos_shift_sequence_alert_per_cashup"),
		]

	def __str__(self):
		return f"{self.site} / {self.cash_up_record.business_date} / {self.cash_up_record.shift_label} / POS shift mismatch"


class AirtimeSequenceAlert(models.Model):
	site = models.ForeignKey(Site, on_delete=models.CASCADE, related_name="airtime_sequence_alerts")
	cash_up_record = models.ForeignKey(CashUpShiftRecord, on_delete=models.CASCADE, related_name="airtime_sequence_alerts")
	card_index = models.PositiveSmallIntegerField()
	previous_number = models.CharField(max_length=10, blank=True)
	expected_number = models.CharField(max_length=10, blank=True)
	entered_number = models.CharField(max_length=10, blank=True)
	flagged_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="airtime_sequence_alerts_flagged")
	approved = models.BooleanField(default=False)
	approved_by = models.ForeignKey(
		settings.AUTH_USER_MODEL,
		null=True,
		blank=True,
		on_delete=models.SET_NULL,
		related_name="airtime_sequence_alerts_approved",
	)
	created_at = models.DateTimeField(auto_now_add=True)
	approved_at = models.DateTimeField(null=True, blank=True)

	class Meta:
		ordering = ["-created_at"]
		constraints = [
			models.UniqueConstraint(fields=["cash_up_record", "card_index"], name="unique_airtime_sequence_alert_per_card"),
		]

	def __str__(self):
		return f"{self.site} / {self.cash_up_record.business_date} / {self.cash_up_record.shift_label} / Airtime {self.card_index}"


class CardMachineBatchSequenceAlert(models.Model):
	site = models.ForeignKey(Site, on_delete=models.CASCADE, related_name="card_machine_batch_alerts")
	cash_up_record = models.ForeignKey(CashUpShiftRecord, on_delete=models.CASCADE, related_name="card_machine_batch_alerts")
	card_machine = models.ForeignKey(ManualShopPoint, on_delete=models.CASCADE, related_name="batch_sequence_alerts")
	previous_number = models.CharField(max_length=30, blank=True)
	expected_number = models.CharField(max_length=30, blank=True)
	entered_number = models.CharField(max_length=30, blank=True)
	flagged_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="card_machine_batch_alerts_flagged")
	approved = models.BooleanField(default=False)
	approved_by = models.ForeignKey(
		settings.AUTH_USER_MODEL,
		null=True,
		blank=True,
		on_delete=models.SET_NULL,
		related_name="card_machine_batch_alerts_approved",
	)
	created_at = models.DateTimeField(auto_now_add=True)
	approved_at = models.DateTimeField(null=True, blank=True)

	class Meta:
		ordering = ["-created_at"]
		constraints = [
			models.UniqueConstraint(fields=["cash_up_record", "card_machine"], name="unique_cashup_card_machine_batch_alert"),
		]

	def __str__(self):
		return f"{self.site} / {self.cash_up_record.business_date} / {self.cash_up_record.shift_label} / {self.card_machine} batch mismatch"


class FuelReadingSequenceAlert(models.Model):
	READING_TYPE_CHOICES = [
		("electronic", "Electronic"),
		("mechanical", "Mechanical"),
	]

	site = models.ForeignKey(Site, on_delete=models.CASCADE, related_name="fuel_reading_sequence_alerts")
	daily_reading = models.ForeignKey("DailyFuelReading", on_delete=models.CASCADE, related_name="sequence_alerts")
	nozzle = models.ForeignKey(Nozzle, on_delete=models.PROTECT, related_name="sequence_alerts")
	reading_type = models.CharField(max_length=16, choices=READING_TYPE_CHOICES, default="electronic")
	previous_reading = models.DecimalField(max_digits=14, decimal_places=2)
	entered_opening = models.DecimalField(max_digits=14, decimal_places=2)
	flagged_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="fuel_reading_alerts_flagged")
	approved = models.BooleanField(default=False)
	approved_by = models.ForeignKey(
		settings.AUTH_USER_MODEL,
		null=True,
		blank=True,
		on_delete=models.SET_NULL,
		related_name="fuel_reading_alerts_approved",
	)
	created_at = models.DateTimeField(auto_now_add=True)
	approved_at = models.DateTimeField(null=True, blank=True)

	class Meta:
		ordering = ["-created_at"]
		constraints = [
			models.UniqueConstraint(
				fields=["daily_reading", "nozzle", "reading_type"],
				name="unique_fuel_reading_alert_type",
			),
		]

	def __str__(self):
		return f"{self.site} / {self.daily_reading.business_date} / {self.daily_reading.shift_label} / {self.nozzle} opening mismatch"


class DailyFuelReading(models.Model):
	site = models.ForeignKey(Site, on_delete=models.PROTECT, related_name="daily_fuel_readings")
	business_date = models.DateField()
	shift_label = models.CharField(max_length=SHIFT_LABEL_MAX_LENGTH)
	created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="daily_fuel_readings_created")
	updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="daily_fuel_readings_updated")
	fuel_sales = models.JSONField(default=dict, blank=True)
	created_at = models.DateTimeField(auto_now_add=True)
	updated_at = models.DateTimeField(auto_now=True)

	class Meta:
		ordering = ["-business_date", "shift_label"]
		constraints = [
			models.UniqueConstraint(fields=["site", "business_date", "shift_label"], name="unique_daily_fuel_reading_per_site_shift"),
		]

	def clean(self):
		if self.site_id and self.shift_label not in self.site.get_shift_names():
			raise ValidationError({"shift_label": "Select a shift configured for this site."})

	def __str__(self):
		return f"{self.site} / {self.business_date} / {self.shift_label}"


class TankDipReading(models.Model):
	daily_reading = models.ForeignKey(DailyFuelReading, on_delete=models.CASCADE, related_name="tank_readings")
	tank = models.ForeignKey(Tank, on_delete=models.PROTECT, related_name="dip_readings")
	opening_dip_litres = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
	dip_litres = models.DecimalField(max_digits=12, decimal_places=2)
	depth_cm = models.DecimalField(max_digits=8, decimal_places=2, null=True, blank=True, verbose_name="Depth (cm)")

	class Meta:
		constraints = [
			models.UniqueConstraint(fields=["daily_reading", "tank"], name="unique_tank_dip_per_daily_reading"),
			models.CheckConstraint(
				condition=models.Q(dip_litres__gte=0)
				| models.Q(dip_litres__isnull=True),
				name="tank_dip_nonnegative",
			),
			models.CheckConstraint(
				condition=models.Q(opening_dip_litres__isnull=True) | models.Q(opening_dip_litres__gte=0),
				name="tank_opening_dip_nonnegative",
			),
		]

	def clean(self):
		if self.daily_reading_id and self.tank_id and self.daily_reading.site_id != self.tank.site_id:
			raise ValidationError({"tank": "The selected tank must belong to the reading site."})
		if self.tank_id and self.tank.capacity_litres is not None:
			capacity = self.tank.capacity_litres
			if self.dip_litres is not None and self.dip_litres > capacity:
				raise ValidationError({"dip_litres": "The dip reading cannot exceed tank capacity."})
			if self.opening_dip_litres is not None and self.opening_dip_litres > capacity:
				raise ValidationError({"opening_dip_litres": "The opening dip cannot exceed tank capacity."})


class NozzleFuelReading(models.Model):
	daily_reading = models.ForeignKey(DailyFuelReading, on_delete=models.CASCADE, related_name="nozzle_readings")
	nozzle = models.ForeignKey(Nozzle, on_delete=models.PROTECT, related_name="daily_readings")
	mechanical_opening_reading = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
	mechanical_reading = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
	electronic_opening_reading = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
	electronic_reading = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)

	class Meta:
		constraints = [
			models.UniqueConstraint(fields=["daily_reading", "nozzle"], name="unique_nozzle_reading_per_daily_reading"),
			models.CheckConstraint(
				condition=(
					(models.Q(mechanical_opening_reading__isnull=True) | models.Q(mechanical_opening_reading__gte=0))
					& (models.Q(mechanical_reading__isnull=True) | models.Q(mechanical_reading__gte=0))
					& (models.Q(electronic_opening_reading__isnull=True) | models.Q(electronic_opening_reading__gte=0))
					& (models.Q(electronic_reading__isnull=True) | models.Q(electronic_reading__gte=0))
				),
				name="nozzle_values_nonnegative",
			),
		]

	def clean(self):
		if self.daily_reading_id and self.nozzle_id and self.daily_reading.site_id != self.nozzle.tank.site_id:
			raise ValidationError({"nozzle": "The selected nozzle must belong to the reading site."})


class SiteGroup(models.Model):
	site = models.ForeignKey(Site, on_delete=models.CASCADE, related_name="groups")
	django_group = models.OneToOneField(
		"auth.Group",
		on_delete=models.CASCADE,
		related_name="fuel_site_group",
	)
	name = models.CharField(max_length=100)
	users = models.ManyToManyField(settings.AUTH_USER_MODEL, blank=True, related_name="fuel_site_groups")
	form_permissions = models.JSONField(default=list, blank=True)
	created_at = models.DateTimeField(auto_now_add=True)

	class Meta:
		ordering = ["name"]
		constraints = [
			models.UniqueConstraint(fields=["site", "name"], name="unique_site_group_name"),
		]

	def save(self, *args, **kwargs):
		django_name = f"Site {self.site_id} - {self.name}"
		if not self.django_group_id:
			group, _ = Group.objects.get_or_create(name=django_name)
			self.django_group = group
		elif self.django_group.name != django_name:
			self.django_group.name = django_name
			self.django_group.save(update_fields=["name"])
		super().save(*args, **kwargs)

	def __str__(self):
		return f"{self.site}: {self.name}"


class SiteAuditEvent(models.Model):
	class Origin(models.TextChoices):
		SITE = "SITE", "Site workflow"
		HQ = "HQ", "Head office"

	site = models.ForeignKey(Site, on_delete=models.PROTECT, related_name="audit_events")
	actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="fuel_audit_events")
	origin = models.CharField(max_length=4, choices=Origin.choices, default=Origin.SITE)
	category = models.CharField(max_length=40)
	object_label = models.CharField(max_length=160)
	action = models.CharField(max_length=20)
	before = models.JSONField(default=dict, blank=True)
	after = models.JSONField(default=dict, blank=True)
	created_at = models.DateTimeField(auto_now_add=True)

	class Meta:
		ordering = ["-created_at"]

	def __str__(self):
		return f"{self.action}: {self.object_label}"


@receiver(post_delete, sender=SiteGroup)
def delete_site_group_auth_group(sender, instance, **kwargs):
	if instance.django_group_id:
		Group.objects.filter(pk=instance.django_group_id).delete()
