import json
import calendar
import re
from datetime import date, timedelta
from decimal import Decimal

from django.contrib.auth import login as auth_login
from django.contrib.auth.decorators import login_required
from django.contrib.auth.views import LoginView
from django.contrib import messages
from django.core import signing
from django.db import connection, transaction
from django.db.models import Q
from django.http import Http404, HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.contrib.auth.models import User
from django.db.models import Count

from django.views.decorators.http import require_POST
from .forms import (
	BookInFuelForm,
	CashUpEntryForm,
	FirstHQUserForm,
	FuelSalesForm,
	FuelTransferForm,
	ElectronicReadingForm,
	MechanicalReadingForm,
	SiteGroupForm,
	SiteUserEditForm,
	TankReadingForm,
	SiteUserCreateForm,
)
from .models import (
	AirtimeSequenceAlert,
	CardMachineBatchSequenceAlert,
	CashUpAdditional,
	CashUpShiftRecord,
	DailyFuelReading,
	FuelBooking,
	FuelTransfer,
	FuelReadingSequenceAlert,
	ManualShopPoint,
	NozzleFuelReading,
	Nozzle,
	POSReportAttachment,
	POSShiftSequenceAlert,
	ShiftEntry,
	Site,
	SiteAuditEvent,
	SiteGroup,
	TankDipReading,
	UserProfile,
)
from .models import SITE_FORM_PERMISSION_CHOICES
from .report_parser import ReportParseError, parse_pdf


SITE_FORM_LABELS = {
	"book-in-fuel": "Book IN Fuel",
	"transfer-fuel": "Transfer Fuel",
	"daily-fuel-readings": "Fuel Readings",
	"cash-up": "Cash Up",
}
FUEL_READING_FORM_LABELS = {
	"fuel-sales": "Fuel Sales",
	"tank-reading": "Tank Reading",
	"mechanical-readings": "Mechanical Readings",
	"electronic-readings": "Electronic Readings",
}
CASH_UP_TAB_LABELS = (
	("fuel", "Total Sales"),
	("cash", "Cash"),
	("vouchers", "Vouchers"),
	("sales-account", "Account"),
	("payouts", "Payouts"),
	("manual-shop", "Card Machines"),
	("cash-up-additional", "Additional"),
	("airtime", "Airtime"),
	("summary", "Summary"),
)


def _first_hq_user_setup_available():
	return not User.objects.exists() and not UserProfile.objects.filter(role=UserProfile.Role.HQ).exists()


class FuelLedgerLoginView(LoginView):
	template_name = "registration/login.html"

	def get_success_url(self):
		profile = _profile(self.request.user)
		if self.request.user.is_superuser or (profile and profile.role == UserProfile.Role.HQ):
			return reverse("hq-dashboard")
		if profile and profile.site_id:
			return reverse("site-dashboard", args=[profile.site.slug])
		return reverse("home")

	def get_context_data(self, **kwargs):
		context = super().get_context_data(**kwargs)
		context["first_hq_user_setup_available"] = _first_hq_user_setup_available()
		return context


def first_hq_user_setup(request):
	if not _first_hq_user_setup_available():
		raise Http404
	form = FirstHQUserForm(request.POST or None)
	if request.method == "POST" and form.is_valid():
		with transaction.atomic():
			if connection.vendor == "postgresql":
				with connection.cursor() as cursor:
					cursor.execute("SELECT pg_advisory_xact_lock(%s)", [48273190522])
			if not _first_hq_user_setup_available():
				raise Http404
			user = form.save(commit=False)
			user.is_staff = True
			user.save()
			UserProfile.objects.create(user=user, role=UserProfile.Role.HQ)
		auth_login(request, user)
		return redirect("hq-dashboard")
	return render(request, "registration/first_hq_user.html", {"form": form})


def _selected_business_date(request):
	today = timezone.localdate()
	try:
		selected_date = date.fromisoformat(request.GET.get("date", ""))
	except (TypeError, ValueError):
		selected_date = today
	if selected_date > today:
		selected_date = today
	return selected_date, today


def _profile(user):
	if user.is_superuser:
		return None
	try:
		return user.fuel_profile
	except Exception:
		return None


def _can_manage_site_users(user, site):
	if user.is_superuser:
		return True
	profile = _profile(user)
	return bool(profile and (profile.role == "HQ" or (profile.site_id == site.id and profile.can_manage_users)))


def _site_form_permissions(user, site):
	all_permissions = {permission for permission, _ in SITE_FORM_PERMISSION_CHOICES}
	if user.is_superuser:
		return all_permissions
	profile = _profile(user)
	if not profile or profile.site_id != site.id:
		return set()
	if profile.role == UserProfile.Role.HQ:
		return all_permissions
	permissions = set(profile.form_permissions)
	for group_permissions in SiteGroup.objects.filter(site=site, users=user).values_list("form_permissions", flat=True):
		permissions.update(group_permissions)
	return permissions


def _can_access_site_form(user, site, form_key):
	if form_key == "transfer-fuel":
		form_key = "book-in-fuel"
	if form_key == "fuel-sales":
		form_key = "tank-reading"
	permissions = _site_form_permissions(user, site)
	if form_key == "daily-fuel-readings":
		return any(
			_site_uses_fuel_reading(site, key)
			and (key in permissions or (key == "fuel-sales" and "tank-reading" in permissions))
			for key in FUEL_READING_FORM_LABELS
		)
	return form_key in permissions


def _site_uses_fuel_reading(site, reading_type):
	return getattr(site, {
		"tank-reading": "use_tank_readings",
		"fuel-sales": "use_fuel_sales",
		"mechanical-readings": "use_mechanical_readings",
		"electronic-readings": "use_electronic_readings",
	}[reading_type])


def _site_fuel_reading_types(site):
	return [key for key in FUEL_READING_FORM_LABELS if _site_uses_fuel_reading(site, key)]


def _fuel_workflow_redirect(request, site, selected_date, shift_label, form_key, label, save_mode, next_form=None, stay_on_continue=False):
	messages.success(request, f"{label} saved.")
	date_query = f"date={selected_date.isoformat()}&shift={shift_label}"
	draft_saved_query = f"&workflow_saved={form_key}"
	if save_mode == "exit":
		return redirect(f"{reverse('site-dashboard', args=[site.slug])}?{date_query}{draft_saved_query}")
	if save_mode == "continue":
		if stay_on_continue:
			if form_key in FUEL_READING_FORM_LABELS:
				destination = reverse("fuel-reading-entry", args=[site.slug, form_key])
			else:
				destination = reverse("blank-site-form", args=[site.slug, form_key])
			return redirect(f"{destination}?{date_query}{draft_saved_query}")
		if next_form is None:
			return redirect(f"{reverse('site-dashboard', args=[site.slug])}?{date_query}{draft_saved_query}")
		if next_form in FUEL_READING_FORM_LABELS:
			destination = reverse("fuel-reading-entry", args=[site.slug, next_form])
		else:
			destination = reverse("blank-site-form", args=[site.slug, next_form])
		return redirect(f"{destination}?{date_query}{draft_saved_query}")
	if form_key in FUEL_READING_FORM_LABELS:
		destination = reverse("fuel-reading-entry", args=[site.slug, form_key])
	else:
		destination = reverse("blank-site-form", args=[site.slug, form_key])
	return redirect(f"{destination}?{date_query}{draft_saved_query}")


def _record_audit(site, actor, category, object_label, action, before=None, after=None):
	return SiteAuditEvent.objects.create(
		site=site,
		actor=actor,
		origin=SiteAuditEvent.Origin.SITE,
		category=category,
		object_label=object_label,
		action=action,
		before=before or {},
		after=after or {},
	)


@login_required
def home(request):
	profile = _profile(request.user)
	if request.user.is_superuser or (profile and profile.role == "HQ"):
		return redirect("hq-dashboard")
	if profile and profile.site_id:
		return redirect("site-dashboard", slug=profile.site.slug)
	return HttpResponseForbidden("Your account needs a role and site assignment.")


@login_required
def hq_dashboard(request):
	if not request.user.is_superuser and (not _profile(request.user) or _profile(request.user).role != "HQ"):
		return HttpResponseForbidden("HQ access is restricted to HQ users.")
	sites = Site.objects.filter(is_active=True).annotate(
		pos_pdf_count=Count("pos_report_attachments", filter=Q(pos_report_attachments__pdf__gt="")),
	).order_by("name")
	pending_airtime_alerts = AirtimeSequenceAlert.objects.filter(approved=False).select_related(
		"site", "cash_up_record", "flagged_by",
	).order_by("-created_at")
	pending_card_machine_alerts = CardMachineBatchSequenceAlert.objects.filter(approved=False).select_related(
		"site", "cash_up_record", "card_machine", "flagged_by",
	).order_by("-created_at")
	pending_fuel_reading_alerts = FuelReadingSequenceAlert.objects.filter(approved=False).select_related(
		"site", "daily_reading", "nozzle", "flagged_by",
	).order_by("-created_at")
	pending_pos_shift_alerts = POSShiftSequenceAlert.objects.filter(approved=False).select_related(
		"site", "cash_up_record", "flagged_by",
	).order_by("-created_at")
	notification_groups = {}
	for kind, alerts in (
		("airtime", pending_airtime_alerts),
		("card_machine", pending_card_machine_alerts),
		("fuel_reading", pending_fuel_reading_alerts),
		("pos_shift", pending_pos_shift_alerts),
	):
		for alert in alerts:
			group = notification_groups.setdefault(alert.site_id, {"site": alert.site, "notifications": []})
			group["notifications"].append({"kind": kind, "alert": alert})
	notification_groups = sorted(
		notification_groups.values(),
		key=lambda group: group["site"].name.casefold(),
	)
	for group in notification_groups:
		group["notifications"].sort(key=lambda item: item["alert"].created_at, reverse=True)
	notifications_by_site = {
		group["site"].pk: group["notifications"]
		for group in notification_groups
	}
	sites = list(sites)
	for site in sites:
		site.notifications = notifications_by_site.get(site.pk, [])
	return render(request, "ledger/hq_dashboard.html", {
		"sites": sites,
		"pending_airtime_alerts": pending_airtime_alerts,
		"pending_card_machine_alerts": pending_card_machine_alerts,
		"pending_fuel_reading_alerts": pending_fuel_reading_alerts,
		"notification_groups": notification_groups,
		"notification_count": (
			len(pending_airtime_alerts)
			+ len(pending_card_machine_alerts)
			+ len(pending_fuel_reading_alerts)
			+ len(pending_pos_shift_alerts)
		),
	})


@login_required
def pos_clearance(request, slug):
	profile = _profile(request.user)
	if not request.user.is_superuser and (not profile or profile.role != UserProfile.Role.HQ):
		return HttpResponseForbidden("HQ access is restricted to HQ users.")
	site = get_object_or_404(Site, slug=slug)
	if request.method == "POST":
		action = request.POST.get("action")
		if request.POST.get("confirm") != "on":
			messages.error(request, "Confirm the POS PDF clearance action before continuing.")
		else:
			attachments = POSReportAttachment.objects.filter(site=site).exclude(pdf="")
			if action == "clear_all":
				selected = attachments
				description = "all POS PDFs"
			elif action == "clear_date":
				try:
					selected_date = date.fromisoformat(request.POST.get("business_date", ""))
				except (TypeError, ValueError):
					selected_date = None
				if selected_date is None:
					messages.error(request, "Select a valid report date.")
					selected = None
				else:
					selected = attachments.filter(business_date=selected_date)
					description = f"POS PDFs for {selected_date:%d %b %Y}"
			elif action == "keep_days":
				try:
					keep_days = int(request.POST.get("keep_days", ""))
				except (TypeError, ValueError):
					keep_days = 0
				if keep_days not in {7, 14, 30, 60, 90}:
					messages.error(request, "Select a valid retention period.")
					selected = None
				else:
					cutoff = timezone.now() - timedelta(days=keep_days)
					selected = attachments.filter(uploaded_at__lt=cutoff)
					description = f"POS PDFs older than {keep_days} days"
			else:
				messages.error(request, "Choose a valid POS clearance action.")
				selected = None
			if selected is not None:
				cleared_count = 0
				for attachment in selected.iterator():
					attachment.pdf.delete(save=True)
					cleared_count += 1
				messages.success(
					request,
					f"Removed {cleared_count} PDF attachment(s) from {description}. Imported cash-up and reading data was not changed.",
				)
		return redirect("pos-clearance", slug=site.slug)

	attachments = POSReportAttachment.objects.filter(site=site).exclude(pdf="").order_by("-uploaded_at")
	return render(request, "ledger/pos_clearance.html", {
		"site": site,
		"attachments": attachments[:100],
		"attachment_count": attachments.count(),
		"report_dates": attachments.values("business_date").annotate(pdf_count=Count("pk")).order_by("-business_date"),
		"retention_days": (7, 14, 30, 60, 90),
	})


@login_required
@require_POST
def approve_airtime_sequence_alert(request, alert_id):
	profile = _profile(request.user)
	if not request.user.is_superuser and (not profile or profile.role != UserProfile.Role.HQ):
		return HttpResponseForbidden("Only HQ users can approve Airtime sequence alerts.")
	alert = get_object_or_404(AirtimeSequenceAlert, pk=alert_id, approved=False)
	alert.approved = True
	alert.approved_by = request.user
	alert.approved_at = timezone.now()
	alert.save(update_fields=["approved", "approved_by", "approved_at"])
	messages.success(request, "Airtime sequence flag approved and cleared.")
	return redirect("hq-dashboard")


@login_required
@require_POST
def approve_fuel_reading_sequence_alert(request, alert_id):
	profile = _profile(request.user)
	if not request.user.is_superuser and (not profile or profile.role != UserProfile.Role.HQ):
		return HttpResponseForbidden("Only HQ users can approve fuel reading alerts.")
	alert = get_object_or_404(FuelReadingSequenceAlert, pk=alert_id, approved=False)
	alert.approved = True
	alert.approved_by = request.user
	alert.approved_at = timezone.now()
	alert.save(update_fields=["approved", "approved_by", "approved_at"])
	messages.success(request, "Fuel reading discrepancy approved and cleared.")
	return redirect("hq-dashboard")


@login_required
@require_POST
def approve_pos_shift_sequence_alert(request, alert_id):
	profile = _profile(request.user)
	if not request.user.is_superuser and (not profile or profile.role != UserProfile.Role.HQ):
		return HttpResponseForbidden("Only HQ users can approve POS shift sequence alerts.")
	alert = get_object_or_404(POSShiftSequenceAlert, pk=alert_id, approved=False)
	alert.approved = True
	alert.approved_by = request.user
	alert.approved_at = timezone.now()
	alert.save(update_fields=["approved", "approved_by", "approved_at"])
	messages.success(request, "POS shift sequence alert approved.")
	return redirect("hq-dashboard")


@login_required
@require_POST
def approve_card_machine_batch_alert(request, alert_id):
	profile = _profile(request.user)
	if not request.user.is_superuser and (not profile or profile.role != UserProfile.Role.HQ):
		return HttpResponseForbidden("Only HQ users can approve card machine batch alerts.")
	alert = get_object_or_404(CardMachineBatchSequenceAlert, pk=alert_id, approved=False)
	alert.approved = True
	alert.approved_by = request.user
	alert.approved_at = timezone.now()
	alert.save(update_fields=["approved", "approved_by", "approved_at"])
	messages.success(request, "Card machine batch sequence flag approved and cleared.")
	return redirect("hq-dashboard")


@login_required
def site_dashboard(request, slug):
	site = request.current_site
	selected_date, today = _selected_business_date(request)
	selected_shift = request.GET.get("shift", "")
	if selected_shift not in site.get_shift_names():
		selected_shift = ""
	permissions = _site_form_permissions(request.user, site)
	return render(request, "ledger/site_dashboard.html", {
		"site": site,
		"tank_count": site.tanks.count(),
		"manual_shop_count": site.manual_shop_points.count(),
		"selected_date": selected_date,
		"today": today,
		"shift_names": site.get_shift_names(),
		"selected_shift": selected_shift,
		"shift_label": selected_shift,
		"site_forms": {
			key: label
			for key, label in SITE_FORM_LABELS.items()
			if key not in {"daily-fuel-readings", "cash-up"}
			and (key in permissions or (key == "transfer-fuel" and "book-in-fuel" in permissions))
		},
		"fuel_reading_forms": [
			{"key": key, "label": label}
			for key, label in FUEL_READING_FORM_LABELS.items()
			if _site_uses_fuel_reading(site, key)
			and (key in permissions or (key == "fuel-sales" and "tank-reading" in permissions))
		],
		"can_import_fuel_report": (
			all(_site_uses_fuel_reading(site, key) for key in ("electronic-readings", "fuel-sales"))
			and all(_can_access_site_form(request.user, site, key) for key in ("electronic-readings", "cash-up"))
		),
		"cash_up_tabs": [
			{"key": key, "label": tab_label}
			for key, tab_label in _cash_up_tab_labels(site)
		] if "cash-up" in permissions else [],
		"can_manage_users": _can_manage_site_users(request.user, site),
		"history_count": site.audit_events.count(),
	})


@login_required
def blank_site_form(request, slug, form_key):
	label = SITE_FORM_LABELS.get(form_key)
	if label is None:
		raise Http404
	selected_date, today = _selected_business_date(request)
	site = request.current_site
	if not _can_access_site_form(request.user, site, form_key):
		return HttpResponseForbidden("Your account cannot access this form at this site.")
	shift_label = request.POST.get("shift_label") or request.GET.get("shift", "")
	if shift_label not in site.get_shift_names():
		return redirect(f"{reverse('site-dashboard', args=[site.slug])}?date={selected_date.isoformat()}")
	if form_key == "book-in-fuel":
		return _book_in_fuel(request, label, selected_date, today, shift_label)
	if form_key == "transfer-fuel":
		return _transfer_fuel(request, selected_date, shift_label)
	if form_key == "daily-fuel-readings":
		return redirect(f"{reverse('site-dashboard', args=[site.slug])}?date={selected_date.isoformat()}&shift={shift_label}")
	if form_key == "cash-up":
		return _cash_up_entry(request, selected_date, shift_label, "cash")
	return render(request, "ledger/blank_site_form.html", {
		"site": site,
		"form_key": form_key,
		"form_label": label,
		"selected_date": selected_date,
		"shift_label": shift_label,
	})


def _transfer_fuel(request, selected_date, shift_label):
	site = request.current_site
	form = FuelTransferForm(
		site,
		data=request.POST if request.method == "POST" else None,
		initial={"business_date": selected_date, "shift_label": shift_label},
	)
	if request.method == "POST" and form.is_valid():
		save_mode = request.POST.get("save_mode", "tab")
		transfer = FuelTransfer(
			site=site,
			from_tank=form.cleaned_data["from_tank"],
			to_tank=form.cleaned_data["to_tank"],
			business_date=form.cleaned_data["business_date"],
			shift_label=form.cleaned_data["shift_label"],
			amount_litres=form.cleaned_data["amount_litres"],
			created_by=request.user,
		)
		transfer.full_clean()
		transfer.save()
		_record_audit(
			site,
			request.user,
			"Transfer Fuel",
			f"{selected_date.isoformat()} / {shift_label}",
			"created",
			after={
				"from_tank": str(transfer.from_tank),
				"to_tank": str(transfer.to_tank),
				"amount_litres": str(transfer.amount_litres),
			},
		)
		return _fuel_workflow_redirect(
			request,
			site,
			selected_date,
			shift_label,
			"transfer-fuel",
			"Fuel transfer",
			save_mode,
			stay_on_continue=True,
		)
	transfers = FuelTransfer.objects.filter(
		site=site,
		business_date=selected_date,
		shift_label=shift_label,
	).select_related("from_tank", "to_tank", "created_by")
	return render(request, "ledger/transfer_fuel.html", {
		"site": site,
		"form": form,
		"selected_date": selected_date,
		"shift_label": shift_label,
		"has_tanks": site.tanks.exists(),
		"transfers": transfers,
	})


def _book_in_fuel(request, label, selected_date, today, shift_label):
	site = request.current_site
	tanks = list(site.tanks.order_by("name"))
	bookings = list(
		FuelBooking.objects.filter(site=site, business_date=selected_date, shift_label=shift_label)
		.select_related("tank")
		.order_by("delivery_number", "tank__name")
	)
	initial_deliveries = {}
	for booking in bookings:
		delivery = initial_deliveries.setdefault(
			booking.delivery_number,
			{"truck_reference": booking.truck_reference, "quantities": {}},
		)
		delivery["quantities"][booking.tank_id] = booking.qty_litres
	initial_delivery_count = max(initial_deliveries, default=1)
	form = BookInFuelForm(
		tanks,
		site,
		data=request.POST if request.method == "POST" else None,
		initial={
			"business_date": selected_date,
			"shift_label": shift_label,
			"delivery_count": initial_delivery_count,
		},
		initial_deliveries=initial_deliveries,
	)
	try:
		visible_delivery_count = int(form["delivery_count"].value() or initial_delivery_count)
	except (TypeError, ValueError):
		visible_delivery_count = initial_delivery_count
	visible_delivery_count = min(max(visible_delivery_count, 1), FuelBooking.MAX_DELIVERIES_PER_SHIFT)
	if request.method == "POST" and form.is_valid():
		save_mode = request.POST.get("save_mode", "tab")
		before = [
			{
				"delivery": booking.delivery_number,
				"truck_reference": booking.truck_reference,
				"tank": booking.tank.name,
				"quantity": str(booking.qty_litres),
			}
			for booking in bookings
		]
		saved_deliveries = []
		for delivery_number, truck_field, tank_fields in form.delivery_fields[:form.cleaned_data["delivery_count"]]:
			truck_reference = form.cleaned_data[truck_field].strip()
			for tank, field_name in tank_fields:
				quantity = form.cleaned_data[field_name]
				if quantity is not None:
					saved_deliveries.append((delivery_number, truck_reference, tank, quantity))
		bookings_to_create = [
				FuelBooking(
					site=site,
					tank=tank,
					business_date=form.cleaned_data["business_date"],
					shift_label=form.cleaned_data["shift_label"],
					delivery_number=delivery_number,
					truck_reference=truck_reference,
					qty_litres=quantity,
					created_by=request.user,
				)
				for delivery_number, truck_reference, tank, quantity in saved_deliveries
		]
		with transaction.atomic():
			FuelBooking.objects.filter(site=site, business_date=selected_date, shift_label=shift_label).delete()
			for booking in bookings_to_create:
				booking.full_clean()
			FuelBooking.objects.bulk_create(bookings_to_create)
		_record_audit(
			site,
			request.user,
			"Book IN Fuel",
			f"{selected_date.isoformat()} / {shift_label}",
			"saved",
			before={"deliveries": before},
			after={"deliveries": [
				{
					"delivery": delivery_number,
					"truck_reference": truck_reference,
					"tank": tank.name,
					"quantity": str(quantity),
				}
				for delivery_number, truck_reference, tank, quantity in saved_deliveries
			]},
		)
		return _fuel_workflow_redirect(
			request,
			site,
			form.cleaned_data["business_date"],
			shift_label,
			"book-in-fuel",
			"Fuel delivery quantities",
			save_mode,
			stay_on_continue=True,
		)
	delivery_rows = [
		(
			delivery_number,
			form[truck_field],
			[(tank, form[field_name]) for tank, field_name in tank_fields],
		)
		for delivery_number, truck_field, tank_fields in form.delivery_fields[:visible_delivery_count]
	]
	return render(request, "ledger/book_in_fuel.html", {
		"site": site,
		"form_label": label,
		"selected_date": selected_date,
		"shift_label": shift_label,
		"today": today,
		"form": form,
		"delivery_rows": delivery_rows,
		"visible_delivery_count": visible_delivery_count,
		"tanks_data": [{"id": tank.pk, "name": tank.name, "product": tank.product} for tank in tanks],
	})


@login_required
def cash_up_entry(request, slug, section):
	site = request.current_site
	tab_labels = _cash_up_tab_labels(site)
	section_label = dict(tab_labels).get(section)
	if section_label is None:
		raise Http404
	if not _can_access_site_form(request.user, site, "cash-up"):
		return HttpResponseForbidden("Your account cannot access this form at this site.")
	selected_date, _ = _selected_business_date(request)
	shift_label = request.POST.get("shift_label") or request.GET.get("shift", "")
	if shift_label not in site.get_shift_names():
		return redirect(f"{reverse('site-dashboard', args=[site.slug])}?date={selected_date.isoformat()}")
	return _cash_up_entry(request, selected_date, shift_label, section)


@login_required
def cash_up_reports(request, slug):
	site = request.current_site
	if not _can_access_site_form(request.user, site, "cash-up"):
		return HttpResponseForbidden("Your account cannot access cash-up reports at this site.")
	today = timezone.localdate()
	period, from_date, to_date, report_start, report_end = _report_date_range(request.GET, today)
	reference_date = from_date

	shift_names = site.get_shift_names()
	shift_filter = request.GET.get("shift", "all")
	if shift_filter not in shift_names:
		shift_filter = "all"
	selected_shifts = [shift_filter] if shift_filter != "all" else list(shift_names)
	additional_field_ids = list(CashUpAdditional.objects.filter(site=site).values_list("pk", flat=True))
	candidates = list(CashUpShiftRecord.objects.filter(
		site=site,
		business_date__range=(report_start, report_end),
		shift_label__in=selected_shifts,
	).only("business_date", "shift_label", "values"))
	shift_order = {name: index for index, name in enumerate(shift_names)}
	candidates.sort(key=lambda item: (item.business_date, shift_order.get(item.shift_label, -1)))

	base_summary = _cash_up_summary({}, additional_field_ids)
	aggregate_amounts = {row["key"]: Decimal("0") for row in base_summary["rows"]}
	aggregate_sales = Decimal("0")
	aggregate_airtime_slip = Decimal("0")
	report_rows = []
	for record in candidates:
		summary = _cash_up_summary(record.values or {}, additional_field_ids)
		amounts = {row["key"]: row["amount"] for row in summary["rows"]}
		amounts["airtime_slip"] = summary["airtime_slip_total"]
		for key, amount in amounts.items():
			if key != "airtime_slip":
				aggregate_amounts[key] += amount
		aggregate_sales += summary["total_sales"]
		aggregate_airtime_slip += summary["airtime_slip_total"]
		report_rows.append({
			"business_date": record.business_date,
			"shift": record.shift_label,
			"amounts": amounts,
			"accounted_total": summary["accounted_total"],
			"total_sales": summary["total_sales"],
			"difference": summary["difference"],
		})
	aggregate_rows = [
		{**row, "amount": aggregate_amounts[row["key"]]}
		for row in base_summary["rows"]
	]
	aggregate_accounted = sum(aggregate_amounts.values(), Decimal("0"))
	period_labels = {"day": "Day", "week": "Week", "month": "Month", "year": "Year", "manual": "Manual date range"}
	return render(request, "ledger/cash_up_reports.html", {
		"site": site,
		"period": period,
		"period_label": period_labels[period],
		"reference_date": reference_date,
		"from_date": from_date,
		"to_date": to_date,
		"report_start": report_start,
		"report_end": report_end,
		"today": today,
		"shift_names": shift_names,
		"shift_filter": shift_filter,
		"additional_enabled": bool(additional_field_ids),
		"summary_rows": aggregate_rows,
		"summary_accounted_total": aggregate_accounted,
		"summary_total_sales": aggregate_sales,
		"summary_difference": aggregate_accounted - aggregate_sales,
		"summary_airtime_slip_total": aggregate_airtime_slip,
		"report_rows": report_rows,
	})


@login_required
def fuel_reports(request, slug):
	site = request.current_site
	if not _can_access_site_form(request.user, site, "daily-fuel-readings"):
		return HttpResponseForbidden("Your account cannot access fuel reports at this site.")
	today = timezone.localdate()
	period, from_date, to_date, report_start, report_end = _report_date_range(request.GET, today)
	shift_names = site.get_shift_names()
	shift_filter = request.GET.get("shift", "all")
	if shift_filter not in shift_names:
		shift_filter = "all"
	use_tank_readings = site.use_tank_readings
	use_fuel_sales = site.use_fuel_sales
	use_mechanical_readings = site.use_mechanical_readings
	use_electronic_readings = site.use_electronic_readings
	selected_shifts = set(shift_names if shift_filter == "all" else [shift_filter])
	shift_order = {name: index for index, name in enumerate(shift_names)}
	readings = list(
		DailyFuelReading.objects.filter(
			site=site,
			business_date__gte=report_start - timedelta(days=365),
			business_date__lte=report_end,
		).prefetch_related("tank_readings__tank", "nozzle_readings__nozzle__tank")
	)
	readings.sort(key=lambda row: (row.business_date, shift_order.get(row.shift_label, -1)))
	booked_in_by_tank = {}
	transferred_in_by_tank = {}
	transferred_out_by_tank = {}
	transfer_count = 0
	transfer_total_litres = Decimal("0")
	report_transfers = []
	if use_tank_readings:
		bookings = FuelBooking.objects.filter(
			site=site,
			business_date__gte=report_start - timedelta(days=365),
			business_date__lte=report_end,
		).select_related("tank")
		for booking in bookings:
			key = (booking.business_date, booking.shift_label, booking.tank_id)
			booked_in_by_tank[key] = booked_in_by_tank.get(key, Decimal("0")) + booking.qty_litres
	transfers = list(FuelTransfer.objects.filter(
		site=site,
		business_date__lte=report_end,
	).select_related("from_tank", "to_tank"))
	for transfer in transfers:
		key = (transfer.business_date, transfer.shift_label)
		out_key = (*key, transfer.from_tank_id)
		in_key = (*key, transfer.to_tank_id)
		transferred_out_by_tank[out_key] = transferred_out_by_tank.get(out_key, Decimal("0")) + transfer.amount_litres
		transferred_in_by_tank[in_key] = transferred_in_by_tank.get(in_key, Decimal("0")) + transfer.amount_litres
		if report_start <= transfer.business_date <= report_end and transfer.shift_label in selected_shifts:
			transfer_count += 1
			transfer_total_litres += transfer.amount_litres
			report_transfers.append(transfer)
	report_transfers.sort(
		key=lambda transfer: (
			transfer.business_date,
			shift_order.get(transfer.shift_label, -1),
			transfer.created_at,
		),
		reverse=True,
	)
	last_tank_dips = {}
	last_nozzle_readings = {}
	product_labels = {}
	period_products = {}
	detail_rows = []
	product_colors = {}
	product_color_names = ("tone-1", "tone-2", "tone-3", "tone-4", "tone-5", "tone-6")

	def product_key(name):
		return name.strip().casefold()

	def product_color(name):
		key = product_key(name)
		if key not in product_colors:
			product_colors[key] = product_color_names[len(product_colors) % len(product_color_names)]
		return product_colors[key]

	tank_balances = {}
	if use_tank_readings:
		tank_balances = {
			tank.pk: {
				"tank": tank,
				"product_color": product_color(tank.product),
				"balance": None,
				"business_date": None,
			}
			for tank in site.tanks.all()
		}
		latest_tank_readings = TankDipReading.objects.filter(
			tank__site=site,
			daily_reading__business_date__lte=report_end,
		).select_related("tank", "daily_reading").order_by(
			"daily_reading__business_date",
			"daily_reading_id",
		)
		latest_tank_reading_positions = {}
		for tank_reading in latest_tank_readings:
			reading_position = (
				tank_reading.daily_reading.business_date,
				shift_order.get(tank_reading.daily_reading.shift_label, -1),
				tank_reading.daily_reading.created_at,
			)
			latest_position = latest_tank_reading_positions.get(tank_reading.tank_id)
			if latest_position is None or reading_position >= latest_position:
				latest_tank_reading_positions[tank_reading.tank_id] = reading_position
				balance_row = tank_balances[tank_reading.tank_id]
				balance_row.update({
					"balance": tank_reading.dip_litres,
					"business_date": tank_reading.daily_reading.business_date,
				})
		for transfer in transfers:
			transfer_position = (
				transfer.business_date,
				shift_order.get(transfer.shift_label, -1),
				transfer.created_at,
			)
			for tank_id, adjustment in (
				(transfer.from_tank_id, -transfer.amount_litres),
				(transfer.to_tank_id, transfer.amount_litres),
			):
				balance_row = tank_balances.get(tank_id)
				reading_position = latest_tank_reading_positions.get(tank_id)
				if balance_row and balance_row["balance"] is not None and reading_position:
					if transfer_position > reading_position:
						balance_row["balance"] += adjustment

	def fresh_product(name):
		return {
			"product": name,
			"product_color": product_color(name),
			"tank_decrease": Decimal("0"),
			"booked_in": Decimal("0"),
			"fuel_sales": Decimal("0"),
			"mechanical": Decimal("0"),
			"electronic": Decimal("0"),
			"has_tank": False,
			"has_sales": False,
			"has_mechanical": False,
			"has_electronic": False,
		}

	for reading in readings:
		in_period = report_start <= reading.business_date <= report_end and reading.shift_label in selected_shifts
		current_products = {}

		def current_product(name):
			key = product_key(name)
			product_labels.setdefault(key, name.strip())
			return current_products.setdefault(key, fresh_product(product_labels[key]))

		if use_tank_readings:
			for tank_reading in reading.tank_readings.select_related("tank"):
				key = product_key(tank_reading.tank.product)
				previous = last_tank_dips.get(tank_reading.tank_id)
				if in_period:
					product = current_product(tank_reading.tank.product)
					movement_key = (reading.business_date, reading.shift_label, tank_reading.tank_id)
					booked_in = booked_in_by_tank.get(movement_key, Decimal("0"))
					transfer_in = transferred_in_by_tank.get(movement_key, Decimal("0"))
					transfer_out = transferred_out_by_tank.get(movement_key, Decimal("0"))
					product["booked_in"] += booked_in
					previous_dip = previous[1] if previous is not None and previous[0] == key else None
					if previous_dip is None:
						previous_dip = tank_reading.opening_dip_litres
					if previous_dip is not None:
						product["tank_decrease"] += previous_dip - tank_reading.dip_litres + booked_in + transfer_in - transfer_out
						product["has_tank"] = True
				last_tank_dips[tank_reading.tank_id] = (key, tank_reading.dip_litres)

		if in_period and use_fuel_sales:
			for product_name, litres in (reading.fuel_sales or {}).items():
				product = current_product(product_name)
				product["fuel_sales"] += Decimal(str(litres or 0))
				product["has_sales"] = True

		if use_mechanical_readings or use_electronic_readings:
			selected_nozzle_sources = []
			if use_mechanical_readings:
				selected_nozzle_sources.append(("mechanical_reading", "mechanical", "has_mechanical"))
			if use_electronic_readings:
				selected_nozzle_sources.append(("electronic_reading", "electronic", "has_electronic"))
			for nozzle_reading in reading.nozzle_readings.select_related("nozzle__tank"):
				product_name = nozzle_reading.nozzle.tank.product
				key = product_key(product_name)
				previous = last_nozzle_readings.get(nozzle_reading.nozzle_id, {})
				if in_period:
					product = current_product(product_name)
					for reading_field, total_field, has_field in selected_nozzle_sources:
						current_value = getattr(nozzle_reading, reading_field)
						previous_value = previous.get(reading_field) if previous.get("product") == key else None
						if previous_value is None:
							opening_field = "mechanical_opening_reading" if reading_field == "mechanical_reading" else "electronic_opening_reading"
							previous_value = getattr(nozzle_reading, opening_field)
						if current_value is not None and previous_value is not None:
							product[total_field] += current_value - previous_value
							product[has_field] = True
				for reading_field, _, _ in selected_nozzle_sources:
					current_value = getattr(nozzle_reading, reading_field)
					if current_value is not None:
						previous[reading_field] = current_value
				previous["product"] = key
				last_nozzle_readings[nozzle_reading.nozzle_id] = previous

		if not in_period:
			continue
		for key, product in current_products.items():
			if key not in period_products:
				period_products[key] = fresh_product(product["product"])
			period_product = period_products[key]
			period_product["booked_in"] += product["booked_in"]
			for metric in ("tank_decrease", "fuel_sales", "mechanical", "electronic"):
				has_flag = {
					"tank_decrease": "has_tank",
					"fuel_sales": "has_sales",
					"mechanical": "has_mechanical",
					"electronic": "has_electronic",
				}[metric]
				has_metric = product[has_flag]
				if has_metric:
					period_product[metric] += product[metric]
					period_product[has_flag] = True
			row = _fuel_report_display_row(product)
			row.update({"business_date": reading.business_date, "shift": reading.shift_label})
			detail_rows.append(row)

	detail_rows.sort(
		key=lambda row: (row["business_date"], shift_order.get(row["shift"], -1)),
		reverse=True,
	)
	product_rows = []
	for product in sorted(period_products.values(), key=lambda row: row["product"].casefold()):
		product_rows.append(_fuel_report_display_row(product))
	period_labels = {"day": "Day", "week": "Week", "month": "Month", "year": "Year", "manual": "Manual date range"}
	return render(request, "ledger/fuel_reports.html", {
		"site": site,
		"period": period,
		"period_label": period_labels[period],
		"from_date": from_date,
		"to_date": to_date,
		"report_start": report_start,
		"report_end": report_end,
		"today": today,
		"shift_names": shift_names,
		"shift_filter": shift_filter,
		"use_tank_readings": use_tank_readings,
		"use_fuel_sales": use_fuel_sales,
		"use_mechanical_readings": use_mechanical_readings,
		"use_electronic_readings": use_electronic_readings,
		"transfer_count": transfer_count,
		"transfer_total_litres": transfer_total_litres,
		"report_transfers": report_transfers,
		"tank_balances": list(tank_balances.values()),
		"product_rows": product_rows,
		"detail_rows": detail_rows,
	})


def _fuel_report_display_row(values):
	tank = values["tank_decrease"] if values["has_tank"] else None
	sales = values["fuel_sales"] if values["has_sales"] else None
	mechanical = values["mechanical"] if values["has_mechanical"] else None
	electronic = values["electronic"] if values["has_electronic"] else None
	display_values = {
		key: value
		for key, value in values.items()
		if key not in {"has_tank", "has_sales", "has_mechanical", "has_electronic"}
	}
	display_values.update({
		"tank_decrease": tank,
		"fuel_sales": sales,
		"mechanical": mechanical,
		"electronic": electronic,
		"tank_vs_sales": tank - sales if tank is not None and sales is not None else None,
		"mechanical_vs_sales": mechanical - sales if mechanical is not None and sales is not None else None,
		"electronic_vs_sales": electronic - sales if electronic is not None and sales is not None else None,
		"mechanical_vs_electronic": mechanical - electronic if mechanical is not None and electronic is not None else None,
		"tank_vs_mechanical": tank - mechanical if tank is not None and mechanical is not None else None,
		"tank_vs_electronic": tank - electronic if tank is not None and electronic is not None else None,
	})
	for comparison, positive_label, negative_label, positive_tone, negative_tone in (
		("tank_vs_sales", "Shortage", "Surplus", "shortage", "surplus"),
		("mechanical_vs_sales", "Above sales", "Below sales", "higher", "lower"),
		("electronic_vs_sales", "Above sales", "Below sales", "higher", "lower"),
	):
		variance = display_values[comparison]
		if variance is None:
			display_values[f"{comparison}_status"] = None
			display_values[f"{comparison}_tone"] = ""
		elif variance > 0:
			display_values[f"{comparison}_status"] = positive_label
			display_values[f"{comparison}_tone"] = positive_tone
		elif variance < 0:
			display_values[f"{comparison}_status"] = negative_label
			display_values[f"{comparison}_tone"] = negative_tone
		else:
			display_values[f"{comparison}_status"] = "Matched"
			display_values[f"{comparison}_tone"] = "matched"
	return display_values


def _report_date_range(query, today):
	period = query.get("period", "day")
	if period not in {"day", "week", "month", "year", "manual"}:
		period = "day"
	try:
		anchor_date = min(date.fromisoformat(query.get("from_date") or query.get("date", "")), today)
	except (TypeError, ValueError):
		try:
			anchor_date = min(date.fromisoformat(query.get("start_date", "")), today)
		except (TypeError, ValueError):
			anchor_date = today
	if period == "manual":
		from_date = anchor_date
		try:
			to_date = min(date.fromisoformat(query.get("to_date") or query.get("end_date", "")), today)
		except (TypeError, ValueError):
			to_date = from_date
		if to_date < from_date:
			from_date, to_date = to_date, from_date
	else:
		from_date = anchor_date
		if period == "week":
			to_date = anchor_date - timedelta(days=7)
		elif period == "month":
			previous_month = anchor_date.month - 1 or 12
			previous_year = anchor_date.year - (1 if anchor_date.month == 1 else 0)
			to_date = anchor_date.replace(
				year=previous_year,
				month=previous_month,
				day=min(anchor_date.day, calendar.monthrange(previous_year, previous_month)[1]),
			)
		elif period == "year":
			previous_year = anchor_date.year - 1
			to_date = anchor_date.replace(
				year=previous_year,
				day=min(anchor_date.day, calendar.monthrange(previous_year, anchor_date.month)[1]),
			)
		else:
			to_date = anchor_date
	return period, from_date, to_date, min(from_date, to_date), max(from_date, to_date)


def _cash_up_entry(request, selected_date, shift_label, section):
	site = request.current_site
	record = CashUpShiftRecord.objects.filter(site=site, business_date=selected_date, shift_label=shift_label).first()
	initial_values = record.values if record else {}
	previous_airtime_shift_number = _previous_airtime_shift_number(site, selected_date, shift_label)
	previous_airtime_balance = _previous_airtime_balance(site, selected_date, shift_label) if section == "airtime" else None
	airtime_first_card_editable = section == "airtime" and _is_first_airtime_card(site, selected_date, shift_label)
	has_first_card_activity = any(
		initial_values.get(f"{field_name}_1", initial_values.get(field_name)) not in (None, "")
		for field_name in ("airtime_slip", "airtime_system", "airtime_loaded")
	)
	if section == "airtime" and previous_airtime_balance is not None and (not airtime_first_card_editable or not has_first_card_activity):
		first_slip = Decimal(str(initial_values.get("airtime_slip_1", initial_values.get("airtime_slip")) or 0))
		first_loaded = Decimal(str(initial_values.get("airtime_loaded_1", initial_values.get("airtime_loaded")) or 0))
		current_airtime_balance = previous_airtime_balance - first_slip + first_loaded
		initial_values = {
			**initial_values,
			"airtime_balance_1": str(current_airtime_balance),
			"airtime_balance": str(current_airtime_balance),
		}
	post_data = request.POST.copy() if request.method == "POST" else None
	form = CashUpEntryForm(
		site,
		section,
		data=post_data,
		initial={"business_date": selected_date, "shift_label": shift_label},
		initial_values=initial_values,
		airtime_first_card_editable=airtime_first_card_editable,
	)
	if request.method == "POST":
		save_mode = request.POST.get("save_mode", "tab")
		airtime_sequence_issues = []
		airtime_sequence_checked = False
		card_machine_sequence_issues = []
		card_machine_sequence_checked = False
		sequence_confirmed = request.POST.get("airtime_sequence_confirmed") == "1"
		if save_mode == "exit":
			try:
				all_tab_values = json.loads(request.POST.get("all_tab_values") or "{}")
			except (TypeError, ValueError):
				all_tab_values = {}
			if not isinstance(all_tab_values, dict):
				all_tab_values = {}
			current_values = {
				key: value
				for key, value in request.POST.items()
				if key not in {"csrfmiddlewaretoken", "save_mode", "all_tab_values"}
			}
			all_tab_values[section] = {**all_tab_values.get(section, {}), **current_values}
			updated_values = dict(initial_values)
			validation_errors = []
			for tab_key, _ in _cash_up_tab_labels(site):
				tab_values = all_tab_values.get(tab_key)
				if not isinstance(tab_values, dict):
					continue
				if tab_key == "airtime":
					airtime_sequence_checked = True
				data = {
					**tab_values,
					"business_date": selected_date.isoformat(),
					"shift_label": shift_label,
				}
				tab_form = CashUpEntryForm(
					site,
					tab_key,
					data=data,
					initial_values=updated_values,
					airtime_first_card_editable=tab_key == "airtime" and _is_first_airtime_card(site, selected_date, shift_label),
				)
				if not tab_form.is_valid():
					validation_errors.append(section_label_for(tab_key))
					continue
				previous_tab_airtime_balance = _previous_airtime_balance(site, selected_date, shift_label) if tab_key == "airtime" else None
				updated_values = _apply_cash_up_form_values(updated_values, tab_form, previous_airtime_balance=previous_tab_airtime_balance)
				if tab_key == "airtime":
					airtime_sequence_issues = _airtime_sequence_issues(updated_values, previous_airtime_shift_number)
					if airtime_sequence_issues and not sequence_confirmed:
						validation_errors.append("Airtime shift numbers need confirmation")
				elif tab_key == "manual-shop":
					card_machine_sequence_checked = True
					card_machine_sequence_issues = _card_machine_batch_issues(
						site, updated_values, selected_date, shift_label,
					)
			if validation_errors:
				form.add_error(None, "Check the invalid entries in these sections before saving all: " + ", ".join(validation_errors))
			else:
				return _complete_cash_up_save(
					request, site, record, initial_values, updated_values, selected_date, shift_label, "exit", section,
					airtime_sequence_issues, airtime_sequence_checked,
					card_machine_sequence_issues, card_machine_sequence_checked,
				)
		elif form.is_valid():
			updated_values = _apply_cash_up_form_values(initial_values, form, previous_airtime_balance=previous_airtime_balance)
			if section == "airtime":
				airtime_sequence_checked = True
				airtime_sequence_issues = _airtime_sequence_issues(updated_values, previous_airtime_shift_number)
				if airtime_sequence_issues and not sequence_confirmed:
					form.add_error(None, "Confirm the Airtime Shift Number sequence before saving.")
				else:
					return _complete_cash_up_save(request, site, record, initial_values, updated_values, selected_date, shift_label, save_mode, section, airtime_sequence_issues, airtime_sequence_checked)
			elif section == "manual-shop":
				card_machine_sequence_checked = True
				card_machine_sequence_issues = _card_machine_batch_issues(
					site, updated_values, selected_date, shift_label,
				)
				return _complete_cash_up_save(
					request, site, record, initial_values, updated_values, selected_date, shift_label, save_mode, section,
					card_machine_sequence_issues=card_machine_sequence_issues,
					card_machine_sequence_checked=card_machine_sequence_checked,
				)
			else:
				return _complete_cash_up_save(request, site, record, initial_values, updated_values, selected_date, shift_label, save_mode, section)
	else:
		save_mode = "tab"
	additional_fields = list(CashUpAdditional.objects.filter(site=site))
	summary = _cash_up_summary(initial_values, [field.pk for field in additional_fields])
	totals = summary["totals"]
	total_group_prefixes = {
		"manual-shop": "manual_",
		"cash-up-additional": "additional_",
	}
	airtime_difference = Decimal(str(initial_values.get("airtime_slip") or 0)) - Decimal(str(initial_values.get("airtime_system") or 0))
	group_totals = {
		"cash": totals["cash"],
		"vouchers": totals["vouchers"],
		"sales_account": totals["sales_account"],
		"arrears_account": totals["arrears_account"],
		"fuel": totals["fuel"],
		"payouts": totals["payouts"],
		"manual-shop": totals["manual_shop"],
		"cash-up-additional": summary["additional_total"],
	}
	try:
		pos_total_credit_card = (
			Decimal(str(initial_values["pos_total_credit_card"]))
			+ Decimal(str(initial_values.get("fleet_card_total") or 0))
			+ Decimal(str(initial_values.get("debit_card_total") or 0))
		)
	except (KeyError, TypeError, ValueError, ArithmeticError):
		pos_total_credit_card = None
	card_machine_rows = [
		{
			"amount": form[f"manual_{point.pk}"],
			"batch": form[f"manual_batch_{point.pk}"],
		}
		for point in ManualShopPoint.objects.filter(site=site)
	] if section == "manual-shop" else []
	repeat_groups = [
		{
			**group,
			"count_field": form[group["count_key"]],
			"total": group_totals[group["key"]],
		}
		for group in form.repeat_groups
	]
	airtime_rows = []
	if section == "airtime":
		if request.method == "POST":
			try:
				row_count = min(max(int(form.data.get("airtime_count", 1) or 1), 1), form.MAX_REPEAT_ROWS)
			except (TypeError, ValueError):
				row_count = 1
		else:
			row_count = form.fields["airtime_count"].initial
		for index in range(1, row_count + 1):
			row_fields = []
			for base, label in (("airtime_slip", "Airtime Slip"), ("airtime_system", "Airtime System"), ("airtime_loaded", "Airtime Loaded"), ("airtime_balance", "Airtime Balance")):
				field_name = f"{base}_{index}"
				if field_name in form.fields:
					row_fields.append((label, form[field_name]))
			if row_fields:
				try:
					difference = Decimal(str(form[f"airtime_slip_{index}"].value() or 0)) - Decimal(str(form[f"airtime_system_{index}"].value() or 0))
				except (ArithmeticError, TypeError, ValueError):
					difference = Decimal("0")
				shift_key = "airtime_shift_nr" if index == 1 else f"airtime_shift_nr_{index}"
				airtime_rows.append({"index": index, "fields": row_fields, "shift_field": form[shift_key], "difference": difference})
	return render(request, "ledger/cash_up.html", {
		"site": site,
		"form": form,
		"section": section,
		"section_label": section_label_for(section),
		"selected_date": selected_date,
		"shift_label": shift_label,
		"cash_up_tabs": [
			{"key": key, "label": label}
			for key, label in _cash_up_tab_labels(site)
		],
		"total_amount": group_totals.get(section, Decimal("0")),
		"group_totals": group_totals,
		"sales_combined_total": totals["sales_accounts_combined"],
		"summary_rows": summary["rows"],
		"summary_accounted_total": summary["accounted_total"],
		"summary_total_sales": summary["total_sales"],
		"summary_difference": summary["difference"],
		"summary_airtime_slip_total": summary["airtime_slip_total"],
		"repeat_groups": repeat_groups,
		"airtime_rows": airtime_rows,
		"airtime_difference": airtime_difference,
		"previous_airtime_balance": previous_airtime_balance,
		"previous_airtime_shift_number": previous_airtime_shift_number,
		"show_total": section in {"cash", "vouchers", "sales-account", "fuel", "payouts", *total_group_prefixes},
		"total_group": section,
		"field_rows": [(key, label, form[key]) for key, label in form.entry_fields],
		"card_machine_rows": card_machine_rows,
		"pos_total_credit_card": pos_total_credit_card,
		"card_machine_difference": (
			Decimal(str(group_totals["manual-shop"])) - pos_total_credit_card
			if pos_total_credit_card is not None else None
		),
		"draft_key": f"{request.user.pk}:{site.pk}:{selected_date.isoformat()}:{shift_label}",
		"next_section": request.POST.get("next_section", "") if request.method == "POST" else "",
	})


def _apply_cash_up_form_values(values, form, previous_airtime_balance=None):
	updated_values = dict(values)
	if form.section == "fuel":
		for saved_key in list(updated_values):
			if saved_key.startswith("fuel_") or saved_key.startswith("fuel_product_"):
				updated_values.pop(saved_key, None)
	if form.section == "airtime":
		original_values = dict(updated_values)
		for saved_key in list(updated_values):
			if saved_key == "airtime_count" or (saved_key.startswith("airtime_shift_nr_") and saved_key[len("airtime_shift_nr_"):].isdigit()) or saved_key in {"airtime_slip", "airtime_system", "airtime_loaded", "airtime_balance"} or any(
				saved_key.startswith(f"{field_name}_") and saved_key[len(field_name) + 1:].isdigit()
				for field_name in ("airtime_slip", "airtime_system", "airtime_loaded", "airtime_balance")
			):
				updated_values.pop(saved_key, None)
		row_count = 1
		if form.is_bound:
			try:
				row_count = min(max(int(form.data.get("airtime_count", 1) or 1), 1), form.MAX_REPEAT_ROWS)
			except (TypeError, ValueError):
				row_count = 1
		else:
			row_count = max(1, max((int(key.split("_")[-1]) for key in updated_values if key.startswith("airtime_slip_") and key.split("_")[-1].isdigit()), default=1))
		total_slip = Decimal("0")
		total_system = Decimal("0")
		total_loaded = Decimal("0")
		if form.airtime_first_card_editable:
			first_balance = form.cleaned_data.get("airtime_balance_1")
			if first_balance in (None, ""):
				first_balance = form.cleaned_data.get("airtime_balance")
		else:
			first_balance = previous_airtime_balance
			if first_balance in (None, ""):
				first_balance = original_values.get("airtime_balance_1", original_values.get("airtime_balance"))
		running_balance = Decimal(str(first_balance or 0))
		for index in range(1, row_count + 1):
			values = {}
			shift_key = "airtime_shift_nr" if index == 1 else f"airtime_shift_nr_{index}"
			shift_number = form.cleaned_data.get(shift_key)
			updated_values[shift_key] = str(shift_number or "")
			for field_name in ("airtime_slip", "airtime_system", "airtime_loaded"):
				value = form.cleaned_data.get(f"{field_name}_{index}")
				if value in (None, "") and index == 1:
					value = form.cleaned_data.get(field_name)
				amount = Decimal(str(value or 0))
				values[field_name] = amount
				updated_values[f"{field_name}_{index}"] = str(value) if value not in (None, "") else ""
			total_slip += values["airtime_slip"]
			total_system += values["airtime_system"]
			total_loaded += values["airtime_loaded"]
			if index > 1 or not form.airtime_first_card_editable:
				running_balance = running_balance - values["airtime_slip"] + values["airtime_loaded"]
			updated_values[f"airtime_balance_{index}"] = str(running_balance)
		updated_values["airtime_slip"] = str(total_slip)
		updated_values["airtime_system"] = str(total_system)
		updated_values["airtime_loaded"] = str(total_loaded)
		updated_values["airtime_balance"] = str(running_balance)
		updated_values["airtime_count"] = row_count
	for key, _ in form.entry_fields:
		if form.section == "airtime":
			continue
		value = form.cleaned_data[key]
		if value in (None, ""):
			updated_values.pop(key, None)
		else:
			updated_values[key] = str(value)
	repeat_counts = dict(updated_values.get("repeat_counts", {}))
	for group in form.repeat_groups:
		repeat_counts[group["key"]] = form.cleaned_data[group["count_key"]]
		legacy_key = {
			"vouchers": "vouchers",
			"payouts": "payout",
			"sales_account": "sales_account",
			"arrears_account": "arrears_account",
		}.get(group["key"])
		if legacy_key:
			updated_values.pop(legacy_key, None)
	if repeat_counts:
		updated_values["repeat_counts"] = repeat_counts
	updated_values["totals"] = _cash_up_totals(updated_values)
	return updated_values


def _complete_cash_up_save(
	request,
	site,
	record,
	before,
	updated_values,
	selected_date,
	shift_label,
	save_mode,
	section,
	airtime_sequence_issues=None,
	airtime_sequence_checked=False,
	card_machine_sequence_issues=None,
	card_machine_sequence_checked=False,
):
	airtime_sequence_issues = airtime_sequence_issues or []
	card_machine_sequence_issues = card_machine_sequence_issues or []
	with transaction.atomic():
		if record is None:
			record = CashUpShiftRecord(
				site=site,
				business_date=selected_date,
				shift_label=shift_label,
				created_by=request.user,
				values=updated_values,
			)
			record.full_clean()
			record.save()
		else:
			record.values = updated_values
			record.full_clean()
			record.save(update_fields=["values", "updated_at"])
		if airtime_sequence_checked:
			issue_by_index = {issue["card_index"]: issue for issue in airtime_sequence_issues}
			for alert in AirtimeSequenceAlert.objects.filter(cash_up_record=record):
				issue = issue_by_index.pop(alert.card_index, None)
				if issue is None:
					alert.delete()
					continue
				alert.previous_number = issue["previous_number"]
				alert.expected_number = issue["expected_number"]
				alert.entered_number = issue["entered_number"]
				alert.flagged_by = request.user
				alert.approved = False
				alert.approved_by = None
				alert.approved_at = None
				alert.save(update_fields=["previous_number", "expected_number", "entered_number", "flagged_by", "approved", "approved_by", "approved_at"])
		for issue in issue_by_index.values() if airtime_sequence_checked else airtime_sequence_issues:
			alert, created = AirtimeSequenceAlert.objects.get_or_create(
				cash_up_record=record,
				card_index=issue["card_index"],
				defaults={
					"site": site,
					"previous_number": issue["previous_number"],
					"expected_number": issue["expected_number"],
					"entered_number": issue["entered_number"],
					"flagged_by": request.user,
				},
			)
			if not created:
				alert.site = site
				alert.previous_number = issue["previous_number"]
				alert.expected_number = issue["expected_number"]
				alert.entered_number = issue["entered_number"]
				alert.flagged_by = request.user
				alert.approved = False
				alert.approved_by = None
				alert.approved_at = None
				alert.save(update_fields=["site", "previous_number", "expected_number", "entered_number", "flagged_by", "approved", "approved_by", "approved_at"])
		if card_machine_sequence_checked:
			issue_by_machine = {issue["machine_id"]: issue for issue in card_machine_sequence_issues}
			for alert in CardMachineBatchSequenceAlert.objects.filter(cash_up_record=record):
				issue = issue_by_machine.pop(alert.card_machine_id, None)
				if issue is None:
					alert.delete()
					continue
				alert.previous_number = issue["previous_number"]
				alert.expected_number = issue["expected_number"]
				alert.entered_number = issue["entered_number"]
				alert.flagged_by = request.user
				alert.approved = False
				alert.approved_by = None
				alert.approved_at = None
				alert.save(update_fields=[
					"previous_number", "expected_number", "entered_number", "flagged_by",
					"approved", "approved_by", "approved_at",
				])
			for issue in issue_by_machine.values():
				alert, created = CardMachineBatchSequenceAlert.objects.get_or_create(
					cash_up_record=record,
					card_machine_id=issue["machine_id"],
					defaults={
						"site": site,
						"previous_number": issue["previous_number"],
						"expected_number": issue["expected_number"],
						"entered_number": issue["entered_number"],
						"flagged_by": request.user,
					},
				)
				if not created:
					alert.site = site
					alert.previous_number = issue["previous_number"]
					alert.expected_number = issue["expected_number"]
					alert.entered_number = issue["entered_number"]
					alert.flagged_by = request.user
					alert.approved = False
					alert.approved_by = None
					alert.approved_at = None
					alert.save(update_fields=[
						"site", "previous_number", "expected_number", "entered_number", "flagged_by",
						"approved", "approved_by", "approved_at",
					])
	_record_audit(
		site,
		request.user,
		"Cash Up",
		f"{selected_date.isoformat()} / {shift_label}",
		"updated" if before else "created",
		before=before,
		after=updated_values,
	)
	if save_mode == "exit":
		messages.success(request, "All cash-up sections saved.")
		return redirect(
			f"{reverse('site-dashboard', args=[site.slug])}"
			f"?date={selected_date.isoformat()}&shift={shift_label}&cashup_saved=all&workflow_saved={section}"
		)
	next_section = request.POST.get("next_section")
	if not next_section and save_mode == "continue" and section == "airtime":
		next_section = "summary"
	if next_section in {key for key, _ in _cash_up_tab_labels(site)}:
		messages.success(request, f"{section_label_for(section)} saved.")
		return redirect(
			f"{reverse('cash-up-entry', args=[site.slug, next_section])}"
			f"?date={selected_date.isoformat()}&shift={shift_label}&saved={section}&workflow_saved={section}"
		)
	messages.success(request, f"{section_label_for(section)} saved.")
	return redirect(
		f"{reverse('cash-up-entry', args=[site.slug, section])}"
		f"?date={selected_date.isoformat()}&shift={shift_label}&saved={section}&workflow_saved={section}"
	)


def _latest_airtime_balance(values):
	if not isinstance(values, dict):
		return None
	balance_values = []
	for key, value in values.items():
		if key.startswith("airtime_balance_") and key[len("airtime_balance_"):].isdigit():
			balance_values.append((int(key[len("airtime_balance_"):]), value))
		elif key == "airtime_balance" and value not in (None, ""):
			balance_values.append((0, value))
	if not balance_values:
		return None
	return Decimal(str(sorted(balance_values)[-1][1]))


def _is_first_airtime_card(site, selected_date, shift_label):
	shift_names = site.get_shift_names()
	if shift_label not in shift_names:
		return False
	airtime_record = Q(values__has_key="airtime_count")
	for key in ("airtime_shift_nr", "airtime_shift_nr_2", "airtime_slip", "airtime_slip_1", "airtime_balance", "airtime_balance_1"):
		airtime_record |= Q(**{f"values__has_key": key})
	candidates = CashUpShiftRecord.objects.filter(
		site=site,
		business_date__lte=selected_date,
		shift_label__in=shift_names,
	).filter(airtime_record).only("business_date", "shift_label")
	first_record = min(candidates, key=lambda item: (item.business_date, shift_names.index(item.shift_label)), default=None)
	return first_record is None or (first_record.business_date == selected_date and first_record.shift_label == shift_label)


def _previous_airtime_balance(site, selected_date, shift_label):
	shift_names = site.get_shift_names()
	if shift_label not in shift_names:
		return None
	shift_order = {name: index for index, name in enumerate(shift_names)}
	current_shift_order = shift_order[shift_label]
	candidates = CashUpShiftRecord.objects.filter(
		site=site,
		business_date__gte=selected_date - timedelta(days=365),
		business_date__lte=selected_date,
	).only("business_date", "shift_label", "values", "updated_at")
	ordered_candidates = sorted(
		candidates,
		key=lambda item: (item.business_date, shift_order.get(item.shift_label, -1)),
		reverse=True,
	)
	for candidate in ordered_candidates:
		if candidate.business_date == selected_date and shift_order.get(candidate.shift_label, -1) >= current_shift_order:
			continue
		value = _latest_airtime_balance(candidate.values)
		if value is not None:
			return value
	return None


def _airtime_shift_numbers(values):
	if not isinstance(values, dict):
		return []
	numbers = []
	for key, value in values.items():
		if key == "airtime_shift_nr":
			index = 1
		elif key.startswith("airtime_shift_nr_") and key[len("airtime_shift_nr_"):].isdigit():
			index = int(key[len("airtime_shift_nr_"):])
		else:
			continue
		while len(numbers) < index:
			numbers.append("")
		numbers[index - 1] = str(value or "").strip()
	return numbers


def _previous_airtime_shift_number(site, selected_date, shift_label):
	shift_names = site.get_shift_names()
	if shift_label not in shift_names:
		return ""
	shift_order = {name: index for index, name in enumerate(shift_names)}
	current_order = shift_order[shift_label]
	candidates = CashUpShiftRecord.objects.filter(
		site=site,
		business_date__lte=selected_date,
	).only("business_date", "shift_label", "values")
	for candidate in sorted(
		candidates,
		key=lambda item: (item.business_date, shift_order.get(item.shift_label, -1)),
		reverse=True,
	):
		if candidate.business_date == selected_date and shift_order.get(candidate.shift_label, -1) >= current_order:
			continue
		numbers = _airtime_shift_numbers(candidate.values)
		for number in reversed(numbers):
			if number:
				return number
	return ""


def _airtime_sequence_issues(values, previous_number):
	issues = []
	previous = str(previous_number or "").strip()
	for card_index, entered in enumerate(_airtime_shift_numbers(values), start=1):
		if not entered:
			continue
		expected = _next_sequence_number(previous)
		if expected and entered != expected:
			issues.append({
				"card_index": card_index,
				"previous_number": previous,
				"expected_number": expected,
				"entered_number": entered,
			})
		previous = entered
	return issues


def _next_sequence_number(previous):
	match = re.fullmatch(r"(.*?)(\d+)", str(previous or "").strip())
	if not match:
		return ""
	next_suffix = str(int(match.group(2)) + 1).zfill(len(match.group(2)))
	return f"{match.group(1)}{next_suffix}"


def _pos_report_site_matches(site, report_site_name):
	normalize = lambda value: re.sub(r"[^a-z0-9]", "", str(value or "").casefold())
	if normalize(site.name) in {"test", "testsite", "testtestsite"}:
		return True

	def site_names(value):
		name = str(value or "").strip()
		names = {normalize(name)} if name else set()
		trading_names = re.split(r"\bt\s*/\s*a\b", name, maxsplit=1, flags=re.IGNORECASE)
		if len(trading_names) > 1 and trading_names[1].strip():
			names.add(normalize(trading_names[1]))
		return names

	return bool(site_names(site.name) & site_names(report_site_name))


def _pos_shift_sequence_issue(site, report_shift_number, selected_date, shift_label):
	entered = str(report_shift_number or "").strip()
	if not entered or not entered.isdigit():
		return None
	shift_names = site.get_shift_names()
	if shift_label not in shift_names:
		return None
	shift_order = {name: index for index, name in enumerate(shift_names)}
	current_order = shift_order[shift_label]
	candidates = CashUpShiftRecord.objects.filter(site=site, business_date__lte=selected_date).only(
		"business_date", "shift_label", "values",
	)
	ordered_candidates = sorted(
		candidates,
		key=lambda item: (item.business_date, shift_order.get(item.shift_label, -1)),
		reverse=True,
	)
	for candidate in ordered_candidates:
		if candidate.business_date == selected_date and shift_order.get(candidate.shift_label, -1) >= current_order:
			continue
		previous = str((candidate.values or {}).get("pos_shift_number") or "").strip()
		if not previous:
			continue
		expected = _next_sequence_number(previous)
		if expected and entered != expected:
			return {
				"previous_number": previous,
				"expected_number": expected,
				"entered_number": entered,
			}
		return None
	return None


def _card_machine_batch_issues(site, values, selected_date, shift_label):
	shift_names = site.get_shift_names()
	if shift_label not in shift_names:
		return []
	shift_order = {name: index for index, name in enumerate(shift_names)}
	current_order = shift_order[shift_label]
	candidates = CashUpShiftRecord.objects.filter(
		site=site,
		business_date__lte=selected_date,
	).only("business_date", "shift_label", "values")
	ordered_candidates = sorted(
		candidates,
		key=lambda item: (item.business_date, shift_order.get(item.shift_label, -1)),
		reverse=True,
	)
	issues = []
	for machine in ManualShopPoint.objects.filter(site=site):
		key = f"manual_batch_{machine.pk}"
		entered = str(values.get(key) or "").strip()
		if not entered:
			continue
		previous = ""
		for candidate in ordered_candidates:
			if candidate.business_date == selected_date and shift_order.get(candidate.shift_label, -1) >= current_order:
				continue
			candidate_number = str((candidate.values or {}).get(key) or "").strip()
			if candidate_number:
				previous = candidate_number
				break
		expected = _next_sequence_number(previous)
		if expected and entered != expected:
			issues.append({
				"machine_id": machine.pk,
				"previous_number": previous,
				"expected_number": expected,
				"entered_number": entered,
			})
	return issues


def _cash_up_totals(values):
	def sum_group(prefix, legacy_key=None):
		group_values = [
			Decimal(str(value or 0))
			for key, value in values.items()
			if key.startswith(prefix) and key[len(prefix):].isdigit()
		]
		if not group_values and legacy_key:
			legacy_value = values.get(legacy_key)
			if legacy_value not in (None, ""):
				group_values.append(Decimal(str(legacy_value)))
		return sum(group_values, Decimal("0"))

	cash = (
		Decimal(str(values.get("coins") or 0))
		+ Decimal(str(values.get("safedrops") or 0))
		+ Decimal(str(values.get("cash_float") or 0))
	)
	sales_account = sum_group("sales_account_", "sales_account")
	arrears_account = sum_group("arrears_account_", "arrears_account")
	legacy_fuel_total = _fuel_total(values, sum_group)
	forecourt_total = Decimal(str(values.get("forecourt_total") or 0))
	shop_total = Decimal(str(values.get("shop_total") or 0))
	manual_shop_total = sum(
		Decimal(str(value or 0))
		for key, value in values.items()
		if key.startswith("manual_") and key[len("manual_"):].isdigit()
	)
	manual_shop_total += Decimal(str(values.get("fleet_card_total") or 0))
	manual_shop_total += Decimal(str(values.get("debit_card_total") or 0))
	fuel_total = legacy_fuel_total
	if any(key in values for key in ("forecourt_total", "shop_total")):
		fuel_total = forecourt_total + shop_total
	return {
		"cash": str(cash),
		"vouchers": str(sum_group("voucher_", "vouchers")),
		"sales_account": str(sales_account),
		"arrears_account": str(arrears_account),
		"sales_accounts_combined": str(sales_account + arrears_account),
		"fuel": str(fuel_total),
		"payouts": str(sum_group("payout_", "payout")),
		"airtime_slip": str(sum_group("airtime_slip_", "airtime_slip")),
		"airtime_loaded": str(Decimal(str(values.get("airtime_loaded") or 0))),
		"manual_shop": str(manual_shop_total),
		"cash_up_additional": str(sum(Decimal(str(value or 0)) for key, value in values.items() if key.startswith("additional_"))),
	}


def _cash_up_summary(values, additional_field_ids=()):
	totals = _cash_up_totals(values)
	additional_total = sum(
		(Decimal(str(values.get(f"additional_{field_id}") or 0)) for field_id in additional_field_ids),
		Decimal("0"),
	)
	rows = [
		{"key": "cash", "label": "Total Cash", "amount": Decimal(totals["cash"])},
		{"key": "vouchers", "label": "Total Vouchers", "amount": Decimal(totals["vouchers"])},
		{"key": "accounts", "label": "Combined Sales and Arrears", "amount": Decimal(totals["sales_accounts_combined"])},
		{"key": "manual", "label": "Total Card Machines", "amount": Decimal(totals["manual_shop"])},
	]
	if additional_field_ids:
		rows.append({"key": "additional", "label": "Total Additional", "amount": additional_total})
	rows.extend([
		{"key": "payouts", "label": "Total Payouts", "amount": Decimal(totals["payouts"]), "class": "cash-up-summary-row--payouts"},
	])
	accounted_total = sum((row["amount"] for row in rows), Decimal("0"))
	total_sales = Decimal(totals["fuel"])
	return {
		"rows": rows,
		"accounted_total": accounted_total,
		"total_sales": total_sales,
		"difference": accounted_total - total_sales,
		"airtime_slip_total": Decimal(totals["airtime_slip"]),
		"additional_total": additional_total,
		"totals": totals,
	}


def _fuel_total(values, legacy_sum_group):
	product_values = [
		Decimal(str(value or 0))
		for key, value in values.items()
		if key.startswith("fuel_product_")
	]
	if product_values:
		return sum(product_values, Decimal("0"))
	if any(key in values for key in ("forecourt_total", "shop_total")):
		return Decimal(str(values.get("forecourt_total") or 0)) + Decimal(str(values.get("shop_total") or 0))
	return legacy_sum_group("fuel_")


def section_label_for(section):
	return dict(CASH_UP_TAB_LABELS)[section]


def _cash_up_tab_labels(site):
	has_additional_fields = CashUpAdditional.objects.filter(site=site).exists()
	return tuple(
		(key, label)
		for key, label in CASH_UP_TAB_LABELS
		if key != "cash-up-additional" or has_additional_fields
		if key != "airtime" or site.use_airtime
	)


@login_required
def daily_fuel_reading_entry(request, slug):
	selected_date, _ = _selected_business_date(request)
	shift_label = request.POST.get("shift_label") or request.GET.get("shift", "")
	return redirect(
		f"{reverse('blank-site-form', args=[request.current_site.slug, 'daily-fuel-readings'])}"
		f"?date={selected_date.isoformat()}&shift={shift_label}"
	)


def _report_nozzle_mapping(site, report_rows, selected_ids=None):
	configured_nozzles = [
		(nozzle, tank)
		for tank in site.tanks.filter(import_to_pos=True).prefetch_related("nozzles")
		for nozzle in tank.nozzles.all()
	]
	nozzle_choices = [
		{
			"id": nozzle.pk,
			"label": f"{nozzle.name} / {tank.name} / {tank.product}",
		}
		for nozzle, tank in configured_nozzles
	]
	labels_by_id = {str(choice["id"]): choice["label"] for choice in nozzle_choices}
	by_number = {}
	for nozzle, _ in configured_nozzles:
		match = re.search(r"(\d+)\s*$", nozzle.name)
		if match:
			by_number.setdefault(int(match.group(1)), []).append(nozzle.pk)
	used_ids = set()
	for row in report_rows:
		selected_id = (selected_ids or {}).get(row["number"])
		if selected_id is None:
			stored_id = site.report_nozzle_mapping.get(str(row["number"]))
			if stored_id is not None and any(nozzle.pk == stored_id for nozzle, _ in configured_nozzles):
				selected_id = stored_id
		if selected_id is None:
			matches = by_number.get(row["number"], [])
			selected_id = matches[0] if len(matches) == 1 and matches[0] not in used_ids else ""
		if selected_id in used_ids:
			selected_id = ""
		row["selected_nozzle_id"] = selected_id
		row["selected_nozzle_label"] = labels_by_id.get(str(selected_id), "")
		if selected_id:
			used_ids.add(selected_id)
	return nozzle_choices


def _report_grade_key(grade):
	return re.sub(r"[^a-z0-9]", "", grade.casefold())


def _exclude_disabled_pos_rows(site, report):
	tanks = list(site.tanks.order_by("name"))
	tanks_by_id = {tank.pk: tank for tank in tanks}
	excluded_rows = list(report.get("excluded_pos_rows", []))
	configured_nozzles = list(
		Nozzle.objects.filter(tank__site=site)
		.select_related("tank")
		.order_by("name")
	)
	nozzles_by_id = {nozzle.pk: nozzle for nozzle in configured_nozzles}

	for report_key in ("nozzles", "mechanical_nozzles"):
		enabled_numbers = set()
		disabled_numbers = set()
		for nozzle in configured_nozzles:
			match = re.search(r"(\d+)\s*$", nozzle.name)
			if not match:
				continue
			number = int(match.group(1))
			if nozzle.tank.import_to_pos:
				enabled_numbers.add(number)
			else:
				disabled_numbers.add(number)
		rows = []
		for row in report.get(report_key, []):
			number = row.get("number")
			stored_nozzle = nozzles_by_id.get(site.report_nozzle_mapping.get(str(number)))
			stored_nozzle_is_disabled = stored_nozzle is not None and not stored_nozzle.tank.import_to_pos
			if stored_nozzle_is_disabled or (number in disabled_numbers and number not in enabled_numbers):
				excluded_rows.append(f"Nozzle {number}")
			else:
				rows.append(row)
		report[report_key] = rows

	active_tank_ids = {tank.pk for tank in tanks if tank.import_to_pos}
	tank_rows = []
	for row in report.get("tank_readings", []):
		row_label = f"Tank row {row.get('row', row['grade_index'])} ({row['grade']} {row['grade_index']})"
		if not site.use_tank_readings:
			excluded_rows.append(f"{row_label} (Tank Reading disabled for site)")
			continue
		mapping_key = f"{_report_grade_key(row['grade'])}_{row['grade_index']}"
		try:
			mapped_tank_id = int(site.report_tank_mapping.get(mapping_key))
		except (TypeError, ValueError):
			mapped_tank_id = None
		mapped_tank = tanks_by_id.get(mapped_tank_id)
		if mapped_tank is None:
			grade_tanks = [
				tank for tank in tanks
				if _report_grade_key(tank.product) == _report_grade_key(row["grade"])
			]
			try:
				grade_index = int(row["grade_index"])
			except (KeyError, TypeError, ValueError):
				grade_index = 0
			if 0 < grade_index <= len(grade_tanks):
				mapped_tank = grade_tanks[grade_index - 1]
		if mapped_tank is not None and mapped_tank.pk not in active_tank_ids:
			excluded_rows.append(row_label)
		else:
			tank_rows.append(row)
	report["tank_readings"] = tank_rows
	report["excluded_pos_rows"] = list(dict.fromkeys(excluded_rows))


def _report_product_mapping(site, report_rows, selected_products=None):
	products = _site_fuel_products(list(site.tanks.all()))
	product_keys = {}
	for product in products:
		product_keys.setdefault(_report_grade_key(product), []).append(product)
	choices = [{"value": product, "label": product} for product in products]
	for row in report_rows:
		mapping_key = _report_grade_key(row["grade"])
		selected = (selected_products or {}).get(mapping_key)
		if selected not in products:
			selected = site.report_product_mapping.get(mapping_key)
		if selected not in products:
			matches = product_keys.get(mapping_key, [])
			selected = matches[0] if len(matches) == 1 else ""
		row["mapping_key"] = mapping_key
		row["selected_product"] = selected or ""
	return choices


def _report_tank_mapping(site, report_rows, selected_tanks=None):
	tanks = list(site.tanks.filter(import_to_pos=True).order_by("name"))
	choices = [{"id": tank.pk, "label": f"{tank.name} / {tank.product}"} for tank in tanks]
	used_ids = set()
	for row in report_rows:
		mapping_key = f"{_report_grade_key(row['grade'])}_{row['grade_index']}"
		selected = (selected_tanks or {}).get(mapping_key)
		if selected is None:
			selected = site.report_tank_mapping.get(mapping_key)
		try:
			selected = int(selected)
		except (TypeError, ValueError):
			selected = None
		if selected not in {tank.pk for tank in tanks} or selected in used_ids:
			selected = None
		if selected is None:
			grade_matches = [
				tank.pk for tank in tanks
				if _report_grade_key(tank.product) == _report_grade_key(row["grade"])
			]
			if len(grade_matches) == 1 and grade_matches[0] not in used_ids:
				selected = grade_matches[0]
		row["mapping_key"] = mapping_key
		row["selected_tank_id"] = selected or ""
		if selected:
			used_ids.add(selected)
	return choices


def _report_opening_mismatches(site, selected_date, shift_label, report_rows, selected_nozzles, reading_type="electronic"):
	previous_reading = _previous_daily_reading(site, selected_date, shift_label, f"{reading_type}-readings")
	if previous_reading is None:
		return []
	previous_values = {
		item.nozzle_id: getattr(item, f"{reading_type}_reading")
		for item in previous_reading.nozzle_readings.all()
		if getattr(item, f"{reading_type}_reading") is not None
	}
	mismatches = []
	for row in report_rows:
		nozzle_id = selected_nozzles.get(row["number"], row.get("selected_nozzle_id"))
		previous_value = previous_values.get(nozzle_id)
		if previous_value is None:
			continue
		opening = Decimal(str(row["opening"]))
		if abs(opening - previous_value) > Decimal("0.01"):
			nozzle = Nozzle.objects.select_related("tank").get(pk=nozzle_id)
			mismatches.append({
				"nozzle_id": nozzle_id,
				"nozzle": f"{nozzle.name} / {nozzle.tank.name} / {nozzle.tank.product}",
				"previous_reading": previous_value,
				"entered_opening": opening,
				"reading_type": reading_type,
			})
	return mismatches


def _report_review_context(site, report, shift_label, selected_nozzles=None, selected_products=None, selected_tanks=None):
	_exclude_disabled_pos_rows(site, report)
	_report_nozzle_mapping(site, report["nozzles"], selected_nozzles)
	_report_nozzle_mapping(site, report.get("mechanical_nozzles", []), selected_nozzles)
	_report_product_mapping(site, report["fuel_sales"], selected_products)
	tank_choices = _report_tank_mapping(site, report["tank_readings"], selected_tanks)
	previous_reading = _previous_daily_reading(
		site, date.fromisoformat(report["business_date"]), shift_label, "electronic-readings",
	)
	previous_values = {
		item.nozzle_id: item.electronic_reading
		for item in previous_reading.nozzle_readings.all()
		if item.electronic_reading is not None
	} if previous_reading else {}
	report_warnings = list(report.get("warnings", []))
	for row in report["nozzles"]:
		try:
			nozzle_id = int(row.get("selected_nozzle_id") or 0)
		except (TypeError, ValueError):
			nozzle_id = 0
		opening = previous_values.get(nozzle_id, Decimal(str(row["opening"])))
		row["previous_reading"] = str(previous_values[nozzle_id]) if nozzle_id in previous_values else None
		row["review_opening"] = str(opening)
		calculated_difference = Decimal(str(row["closing"])) - opening
		row["calculated_difference"] = str(calculated_difference)
		if abs(calculated_difference - Decimal(str(row["totalizer_litres"]))) > Decimal("0.01"):
			report_warnings.append(
				f"Nozzle {row['number']}: closing minus the previous shift reading does not match the report Totalizer in L."
			)
	mechanical_previous_reading = _previous_daily_reading(
		site, date.fromisoformat(report["business_date"]), shift_label, "mechanical-readings",
	)
	mechanical_previous_values = {
		item.nozzle_id: item.mechanical_reading
		for item in mechanical_previous_reading.nozzle_readings.all()
		if item.mechanical_reading is not None
	} if mechanical_previous_reading else {}
	for row in report.get("mechanical_nozzles", []):
		try:
			nozzle_id = int(row.get("selected_nozzle_id") or 0)
		except (TypeError, ValueError):
			nozzle_id = 0
		opening = mechanical_previous_values.get(nozzle_id, Decimal(str(row["opening"])))
		row["previous_reading"] = str(mechanical_previous_values[nozzle_id]) if nozzle_id in mechanical_previous_values else None
		row["review_opening"] = str(opening)
		calculated_difference = Decimal(str(row["closing"])) - opening
		row["calculated_difference"] = str(calculated_difference)
		if abs(calculated_difference - Decimal(str(row["totalizer_litres"]))) > Decimal("0.01"):
			report_warnings.append(
				f"Mechanical nozzle {row['number']}: closing minus the previous shift reading does not match the report Totalizer in L."
			)
	report["warnings"] = list(dict.fromkeys(report_warnings))
	existing_reading = DailyFuelReading.objects.filter(
		site=site,
		business_date=date.fromisoformat(report["business_date"]),
		shift_label=shift_label,
	).first()
	cash_up_record = CashUpShiftRecord.objects.filter(
		site=site,
		business_date=date.fromisoformat(report["business_date"]),
		shift_label=shift_label,
	).first()
	overwrite_existing = bool(existing_reading and (
		existing_reading.fuel_sales
		or existing_reading.tank_readings.exists()
		or existing_reading.nozzle_readings.filter(
			Q(electronic_opening_reading__isnull=False) | Q(electronic_reading__isnull=False)
			| Q(mechanical_opening_reading__isnull=False) | Q(mechanical_reading__isnull=False)
		).exists()
	))
	overwrite_cash_up = bool(cash_up_record and any(
		value not in (None, "")
		for key, value in cash_up_record.values.items()
		if key in {
			"forecourt_total", "shop_total", "safedrops", "cash_float",
			"pos_total_credit_card", "fleet_card_total", "debit_card_total", "voucher_1",
		}
		or re.fullmatch(r"sales_account_\d+|payout_\d+|voucher_\d+", key)
	))
	return {
		"site": site,
		"mode": "review",
		"report": report,
		"report_token": signing.dumps(report, salt="fuel-report-import"),
		"shift_names": site.get_shift_names(),
		"selected_date": date.fromisoformat(report["business_date"]),
		"selected_shift": shift_label,
		"overwrite_existing": overwrite_existing,
		"overwrite_cash_up": overwrite_cash_up,
		"pos_sequence_issue": _pos_shift_sequence_issue(
			site,
			report.get("pos_shift_number"),
			date.fromisoformat(report["business_date"]),
			shift_label,
		),
		"opening_mismatches": (
			_report_opening_mismatches(
				site,
				date.fromisoformat(report["business_date"]),
				shift_label,
				report["nozzles"],
				{row["number"]: row["selected_nozzle_id"] for row in report["nozzles"] if row.get("selected_nozzle_id")},
			)
			+ _report_opening_mismatches(
				site,
				date.fromisoformat(report["business_date"]),
				shift_label,
				report.get("mechanical_nozzles", []),
				{row["number"]: row["selected_nozzle_id"] for row in report.get("mechanical_nozzles", []) if row.get("selected_nozzle_id")},
				reading_type="mechanical",
			)
		),
		"tank_choices": tank_choices,
		"excluded_pos_rows": report.get("excluded_pos_rows", []),
	}


@login_required
def fuel_report_import(request, slug):
	site = request.current_site
	required_reading_types = ("electronic-readings", "fuel-sales")
	if not all(_site_uses_fuel_reading(site, key) for key in required_reading_types):
		raise Http404
	if not all(_can_access_site_form(request.user, site, key) for key in ("electronic-readings", "cash-up")):
		return HttpResponseForbidden("Your account needs access to electronic readings, fuel sales, and cash-up to import this report.")

	shift_names = site.get_shift_names()
	selected_date, _ = _selected_business_date(request)
	selected_shift = request.GET.get("shift", "")
	if selected_shift not in shift_names:
		selected_shift = ""
	context_error = None
	if request.method == "POST" and request.POST.get("selected_date"):
		try:
			selected_date = date.fromisoformat(request.POST["selected_date"])
		except ValueError:
			context_error = "Choose a valid business date from the dashboard."
	context = {
		"site": site,
		"shift_names": shift_names,
		"selected_date": selected_date,
		"selected_shift": selected_shift,
		"mode": "upload",
	}
	if context_error:
		context["error"] = context_error
		return render(request, "ledger/fuel_report_import.html", context)
	if request.method != "POST":
		return render(request, "ledger/fuel_report_import.html", context)

	if request.POST.get("action") == "confirm":
		try:
			payload = signing.loads(request.POST.get("report_token", ""), salt="fuel-report-import", max_age=900)
		except signing.BadSignature:
			context["error"] = "This review has expired or is invalid. Upload the PDF again."
			return render(request, "ledger/fuel_report_import.html", context)
		if payload.get("site_id") != site.pk:
			context["error"] = "This report was prepared for a different site. Upload it again here."
			return render(request, "ledger/fuel_report_import.html", context)
		_exclude_disabled_pos_rows(site, payload)
		if not _pos_report_site_matches(site, payload.get("site_name")):
			context["error"] = "The POS report belongs to a different site. Import it from the matching site."
			return render(request, "ledger/fuel_report_import.html", context)
		try:
			business_date = date.fromisoformat(payload["business_date"])
		except (KeyError, TypeError, ValueError):
			context["error"] = "The report date is invalid. Upload the PDF again."
			return render(request, "ledger/fuel_report_import.html", context)
		shift_label = request.POST.get("shift_label", "")
		if business_date != selected_date or business_date > timezone.localdate() or shift_label not in shift_names:
			context["error"] = "Choose a valid shift for a report date that is not in the future."
			return render(request, "ledger/fuel_report_import.html", context)

		configured_nozzles = {
			nozzle.pk: nozzle
			for nozzle in Nozzle.objects.filter(tank__site=site, tank__import_to_pos=True).select_related("tank")
		}
		configured_tanks = {tank.pk: tank for tank in site.tanks.filter(import_to_pos=True)}
		products = _site_fuel_products(list(configured_tanks.values()))
		mapped_nozzle_ids = [row.get("selected_nozzle_id") for row in payload.get("nozzles", [])]
		mapped_product_names = [row.get("selected_product") for row in payload.get("fuel_sales", [])]
		if (
			not mapped_nozzle_ids
			or any(not nozzle_id for nozzle_id in mapped_nozzle_ids)
			or len(set(mapped_nozzle_ids)) != len(mapped_nozzle_ids)
			or any(product not in products for product in mapped_product_names)
			or len(set(mapped_product_names)) != len(mapped_product_names)
		):
			context.update(_report_review_context(site, payload, shift_label))
			context["report_token"] = request.POST.get("report_token", "")
			context["error"] = (
				"Every POS nozzle and fuel grade must have one precise configured match. "
				"Check the site’s nozzle names and tank products before importing."
			)
			return render(request, "ledger/fuel_report_import.html", context)
		previous_electronic = _previous_daily_reading(
			site, business_date, shift_label, "electronic-readings",
		)
		previous_electronic_values = {
			item.nozzle_id: item.electronic_reading
			for item in previous_electronic.nozzle_readings.all()
			if item.electronic_reading is not None
		} if previous_electronic else {}
		previous_mechanical = _previous_daily_reading(
			site, business_date, shift_label, "mechanical-readings",
		)
		previous_mechanical_values = {
			item.nozzle_id: item.mechanical_reading
			for item in previous_mechanical.nozzle_readings.all()
			if item.mechanical_reading is not None
		} if previous_mechanical else {}
		selected_nozzle_rows = []
		selected_nozzle_ids = set()
		selected_mechanical_rows = []
		selected_mechanical_ids = set()
		selected_product_rows = []
		selected_product_keys = set()
		selected_tank_rows = []
		selected_tank_ids = set()
		selected_nozzles = {}
		selected_products = {}
		selected_tanks = {}
		selected_cash_up = {}
		try:
			for row in payload["nozzles"]:
				nozzle_id = int(row.get("selected_nozzle_id") or 0)
				opening = Decimal(str(previous_electronic_values.get(
					nozzle_id, row["opening"],
				))).quantize(Decimal("0.01"))
				closing = Decimal(row["closing"]).quantize(Decimal("0.01"))
				if nozzle_id not in configured_nozzles or nozzle_id in selected_nozzle_ids:
					raise ValueError
				if opening < 0 or closing < opening or opening.adjusted() > 11 or closing.adjusted() > 11:
					raise ValueError
				selected_nozzle_ids.add(nozzle_id)
				selected_nozzles[row["number"]] = nozzle_id
				selected_nozzle_rows.append((nozzle_id, opening, closing))

			for row in payload.get("mechanical_nozzles", []):
				nozzle_id = selected_nozzles.get(row["number"], row.get("selected_nozzle_id"))
				if nozzle_id not in configured_nozzles or nozzle_id in selected_mechanical_ids:
					raise ValueError
				opening = Decimal(str(previous_mechanical_values.get(nozzle_id, row["opening"]))).quantize(Decimal("0.01"))
				closing = Decimal(row["closing"]).quantize(Decimal("0.01"))
				if opening < 0 or closing < opening or opening.adjusted() > 11 or closing.adjusted() > 11:
					raise ValueError
				selected_mechanical_ids.add(nozzle_id)
				selected_mechanical_rows.append((nozzle_id, opening, closing))

			for row in payload["fuel_sales"]:
				product_key = row["mapping_key"]
				product = row.get("selected_product", "")
				litres = Decimal(row["litres"]).quantize(Decimal("0.01"))
				if product not in products or product_key in selected_product_keys or litres < 0:
					raise ValueError
				selected_product_keys.add(product_key)
				selected_products[product_key] = product
				selected_product_rows.append((product, litres))

			for row in payload["tank_readings"]:
				mapping_key = row["mapping_key"]
				tank_id = int(request.POST.get(f"tank_{mapping_key}", ""))
				opening = Decimal(request.POST.get(f"tank_opening_{mapping_key}", row["opening"])).quantize(Decimal("0.01"))
				closing = Decimal(request.POST.get(f"tank_closing_{mapping_key}", row["closing"])).quantize(Decimal("0.01"))
				if tank_id not in configured_tanks or tank_id in selected_tank_ids:
					raise ValueError
				tank = configured_tanks[tank_id]
				if opening < 0 or closing < 0 or opening.adjusted() > 9 or closing.adjusted() > 9:
					raise ValueError
				if tank.capacity_litres is not None and (opening > tank.capacity_litres or closing > tank.capacity_litres):
					raise ValueError
				selected_tank_ids.add(tank_id)
				selected_tanks[mapping_key] = tank_id
				row["opening"] = str(opening)
				row["closing"] = str(closing)
				selected_tank_rows.append((tank_id, opening, closing))

			for key in ("forecourt_total", "safedrops", "account_1", "payout_1"):
				value = Decimal(request.POST.get(f"cash_up_{key}", payload["cash_up"][key])).quantize(Decimal("0.01"))
				if value < 0 or value > Decimal("100000000"):
					raise ValueError
				selected_cash_up[key] = value
			for key in ("fleet_card_total", "debit_card_total"):
				raw_value = payload["cash_up"].get(key)
				submitted_value = request.POST.get(f"cash_up_{key}")
				if raw_value is None and submitted_value in (None, ""):
					continue
				value = Decimal(str(submitted_value if submitted_value not in (None, "") else raw_value)).quantize(Decimal("0.01"))
				if value < 0 or value > Decimal("100000000"):
					raise ValueError
				selected_cash_up[key] = value
			for key in ("shop_total", "cash_float", "credit_card_total", "voucher_1"):
				raw_value = payload["cash_up"].get(key)
				if raw_value is None:
					continue
				value = Decimal(str(request.POST.get(f"cash_up_{key}", raw_value))).quantize(Decimal("0.01"))
				if value < 0 or value > Decimal("100000000"):
					raise ValueError
				selected_cash_up[key] = value
		except (KeyError, TypeError, ValueError, ArithmeticError):
			context.update(_report_review_context(
				site,
				payload,
				shift_label,
				selected_nozzles,
				selected_products,
				selected_tanks,
			))
			context["report_token"] = request.POST.get("report_token", "")
			context["error"] = "Each report nozzle must map to a unique configured nozzle. Check product, tank, and cash-up values; tank volumes must be nonnegative and within capacity. No data was imported."
			return render(request, "ledger/fuel_report_import.html", context)

		opening_mismatches = _report_opening_mismatches(
			site,
			business_date,
			shift_label,
			payload["nozzles"],
			selected_nozzles,
		) + _report_opening_mismatches(
			site,
			business_date,
			shift_label,
			payload.get("mechanical_nozzles", []),
			selected_nozzles,
			reading_type="mechanical",
		)
		pos_sequence_issue = _pos_shift_sequence_issue(
			site,
			payload.get("pos_shift_number"),
			business_date,
			shift_label,
		)
		if pos_sequence_issue and request.POST.get("pos_sequence_confirmed") != "1":
			context.update(_report_review_context(
				site,
				payload,
				shift_label,
				selected_nozzles,
				selected_products,
				selected_tanks,
			))
			context["report_token"] = request.POST.get("report_token", "")
			context["pos_sequence_issue"] = pos_sequence_issue
			context["error"] = "The POS shift number does not follow the previous shift. Confirm to import and notify HQ."
			return render(request, "ledger/fuel_report_import.html", context)

		with transaction.atomic():
			reading, created = DailyFuelReading.objects.get_or_create(
				site=site,
				business_date=business_date,
				shift_label=shift_label,
				defaults={"created_by": request.user, "updated_by": request.user},
			)
			if not created:
				reading.updated_by = request.user
			reading.full_clean()
			if not created:
				reading.save(update_fields=["updated_by", "updated_at"])
			existing = {
				item.nozzle_id: item
				for item in reading.nozzle_readings.filter(nozzle_id__in=selected_nozzle_ids)
			}
			existing_tanks = {
				item.tank_id: item
				for item in reading.tank_readings.filter(tank_id__in=selected_tank_ids)
			}
			cash_up_record = CashUpShiftRecord.objects.filter(
				site=site,
				business_date=business_date,
				shift_label=shift_label,
			).first()
			cash_up_was_existing = cash_up_record is not None
			cash_up_before = dict(cash_up_record.values) if cash_up_record else {}
			before = {
				"electronic_readings": {
				str(nozzle_id): {
					"opening_reading": str(existing[nozzle_id].electronic_opening_reading) if existing.get(nozzle_id) and existing[nozzle_id].electronic_opening_reading is not None else None,
					"reading": str(existing[nozzle_id].electronic_reading) if existing.get(nozzle_id) and existing[nozzle_id].electronic_reading is not None else None,
				}
				for nozzle_id, _, _ in selected_nozzle_rows
				},
				"mechanical_readings": {
				str(nozzle_id): {
					"opening_reading": str(existing[nozzle_id].mechanical_opening_reading) if existing.get(nozzle_id) and existing[nozzle_id].mechanical_opening_reading is not None else None,
					"reading": str(existing[nozzle_id].mechanical_reading) if existing.get(nozzle_id) and existing[nozzle_id].mechanical_reading is not None else None,
				}
				for nozzle_id, _, _ in selected_mechanical_rows
				},
				"fuel_sales": dict(reading.fuel_sales),
				"cash_up": {
					"forecourt_total": cash_up_before.get("forecourt_total"),
					"safedrops": cash_up_before.get("safedrops"),
					"pos_total_credit_card": cash_up_before.get("pos_total_credit_card"),
					"fleet_card_total": cash_up_before.get("fleet_card_total"),
					"debit_card_total": cash_up_before.get("debit_card_total"),
					"sales_accounts": {
						key: value for key, value in cash_up_before.items()
						if re.fullmatch(r"sales_account_\d+", key)
					},
					"payouts": {
						key: value for key, value in cash_up_before.items()
						if re.fullmatch(r"payout_\d+", key)
					},
				},
				"tank_readings": {
					str(tank_id): {
						"opening_dip_litres": str(existing_tanks[tank_id].opening_dip_litres) if existing_tanks.get(tank_id) and existing_tanks[tank_id].opening_dip_litres is not None else None,
						"dip_litres": str(existing_tanks[tank_id].dip_litres) if existing_tanks.get(tank_id) else None,
					}
					for tank_id, _, _ in selected_tank_rows
				},
			}
			for nozzle_id, opening, closing in selected_nozzle_rows:
				previous = existing.get(nozzle_id)
				nozzle_reading = previous or NozzleFuelReading(daily_reading=reading, nozzle_id=nozzle_id)
				nozzle_reading.electronic_opening_reading = opening
				nozzle_reading.electronic_reading = closing
				if previous is None:
					nozzle_reading.mechanical_opening_reading = None
					nozzle_reading.mechanical_reading = None
				nozzle_reading.full_clean()
				nozzle_reading.save()
				existing[nozzle_id] = nozzle_reading
			for issue in opening_mismatches:
				alert, created_alert = FuelReadingSequenceAlert.objects.get_or_create(
					daily_reading=reading,
					nozzle_id=issue["nozzle_id"],
					reading_type=issue["reading_type"],
					defaults={
						"site": site,
						"previous_reading": issue["previous_reading"],
						"entered_opening": issue["entered_opening"],
						"flagged_by": request.user,
					},
				)
				if not created_alert:
					alert.previous_reading = issue["previous_reading"]
					alert.entered_opening = issue["entered_opening"]
					alert.flagged_by = request.user
					alert.approved = False
					alert.approved_by = None
					alert.approved_at = None
					alert.save(update_fields=["previous_reading", "entered_opening", "flagged_by", "approved", "approved_by", "approved_at"])
			for tank_id, opening, closing in selected_tank_rows:
				tank_reading = existing_tanks.get(tank_id) or TankDipReading(
					daily_reading=reading,
					tank_id=tank_id,
				)
				tank_reading.opening_dip_litres = opening
				tank_reading.dip_litres = closing
				tank_reading.full_clean()
				tank_reading.save()
			for nozzle_id, opening, closing in selected_mechanical_rows:
				nozzle_reading = existing.get(nozzle_id) or NozzleFuelReading(
					daily_reading=reading,
					nozzle_id=nozzle_id,
				)
				nozzle_reading.mechanical_opening_reading = opening
				nozzle_reading.mechanical_reading = closing
				nozzle_reading.full_clean()
				nozzle_reading.save()
			reading.fuel_sales = {product: str(litres) for product, litres in selected_product_rows}
			reading.full_clean()
			reading.save(update_fields=["fuel_sales", "updated_by", "updated_at"])
			cash_up_values = dict(cash_up_before)
			for key in list(cash_up_values):
				if re.fullmatch(r"sales_account_\d+|payout_\d+|voucher_\d+", key):
					cash_up_values.pop(key)
			cash_up_values["forecourt_total"] = str(selected_cash_up["forecourt_total"])
			cash_up_values["safedrops"] = str(selected_cash_up["safedrops"])
			cash_up_values["sales_account_1"] = str(selected_cash_up["account_1"])
			cash_up_values["payout_1"] = str(selected_cash_up["payout_1"])
			for key in ("shop_total", "cash_float", "voucher_1", "fleet_card_total", "debit_card_total"):
				if key in selected_cash_up:
					cash_up_values[key] = str(selected_cash_up[key])
			if "credit_card_total" in selected_cash_up:
				cash_up_values["pos_total_credit_card"] = str(selected_cash_up["credit_card_total"])
			if payload.get("pos_shift_number"):
				cash_up_values["pos_shift_number"] = str(payload["pos_shift_number"])
			repeat_counts = dict(cash_up_values.get("repeat_counts", {}))
			repeat_counts.update({"sales_account": 1, "payouts": 1, "vouchers": 1})
			cash_up_values["repeat_counts"] = repeat_counts
			cash_up_values["totals"] = _cash_up_totals(cash_up_values)
			if cash_up_record is None:
				cash_up_record = CashUpShiftRecord(
					site=site,
					business_date=business_date,
					shift_label=shift_label,
					created_by=request.user,
					values=cash_up_values,
				)
			else:
				cash_up_record.values = cash_up_values
			cash_up_record.full_clean()
			cash_up_record.save()
			if pos_sequence_issue:
				alert, created_alert = POSShiftSequenceAlert.objects.get_or_create(
					cash_up_record=cash_up_record,
					defaults={
						"site": site,
						"previous_number": pos_sequence_issue["previous_number"],
						"expected_number": pos_sequence_issue["expected_number"],
						"entered_number": pos_sequence_issue["entered_number"],
						"flagged_by": request.user,
					},
				)
				if not created_alert:
					alert.site = site
					alert.previous_number = pos_sequence_issue["previous_number"]
					alert.expected_number = pos_sequence_issue["expected_number"]
					alert.entered_number = pos_sequence_issue["entered_number"]
					alert.flagged_by = request.user
					alert.approved = False
					alert.approved_by = None
					alert.approved_at = None
					alert.save(update_fields=[
						"site", "previous_number", "expected_number", "entered_number",
						"flagged_by", "approved", "approved_by", "approved_at",
					])
			elif payload.get("pos_shift_number"):
				POSShiftSequenceAlert.objects.filter(cash_up_record=cash_up_record, approved=False).delete()
			attachment_id = payload.get("attachment_id")
			if attachment_id is not None:
				attachment = get_object_or_404(
					POSReportAttachment,
					pk=attachment_id,
					site=site,
					business_date=business_date,
				)
				attachment.imported_at = timezone.now()
				attachment.save(update_fields=["imported_at"])
			after = {
				"electronic_readings": {
				str(nozzle_id): {"opening_reading": str(opening), "reading": str(closing)}
				for nozzle_id, opening, closing in selected_nozzle_rows
				},
				"mechanical_readings": {
				str(nozzle_id): {"opening_reading": str(opening), "reading": str(closing)}
				for nozzle_id, opening, closing in selected_mechanical_rows
				},
				"fuel_sales": dict(reading.fuel_sales),
				"cash_up": {
					"total_sales": {
						key: cash_up_values[key] for key in ("shop_total", "forecourt_total")
						if key in cash_up_values
					},
					"cash": {
						key: cash_up_values[key] for key in ("safedrops", "cash_float")
						if key in cash_up_values
					},
					"sales_account_1": cash_up_values["sales_account_1"],
					"payout_1": cash_up_values["payout_1"],
					"voucher_1": cash_up_values.get("voucher_1"),
					"pos_total_credit_card": cash_up_values.get("pos_total_credit_card"),
					"fleet_card_total": cash_up_values.get("fleet_card_total"),
					"debit_card_total": cash_up_values.get("debit_card_total"),
				},
				"tank_readings": {
					str(tank_id): {"opening_dip_litres": str(opening), "dip_litres": str(closing)}
					for tank_id, opening, closing in selected_tank_rows
				},
				"opening_mismatches": [
					{
						"nozzle_id": issue["nozzle_id"],
						"previous_reading": str(issue["previous_reading"]),
						"entered_opening": str(issue["entered_opening"]),
					}
					for issue in opening_mismatches
				],
			}
			if request.POST.get("remember_mappings") == "on":
				nozzle_mapping = dict(site.report_nozzle_mapping)
				nozzle_mapping.update({str(row["number"]): nozzle_id for row, (nozzle_id, _, _) in zip(payload["nozzles"], selected_nozzle_rows)})
				product_mapping = dict(site.report_product_mapping)
				product_mapping.update(selected_products)
				tank_mapping = dict(site.report_tank_mapping)
				tank_mapping.update(selected_tanks)
				site.report_nozzle_mapping = nozzle_mapping
				site.report_product_mapping = product_mapping
				site.report_tank_mapping = tank_mapping
				site.save(update_fields=["report_nozzle_mapping", "report_product_mapping", "report_tank_mapping"])
			_record_audit(
				site,
				request.user,
				"Fuel Report Import",
				f"{business_date.isoformat()} / {shift_label}",
				"updated" if not created or cash_up_was_existing or any(value["reading"] is not None for value in before["electronic_readings"].values()) else "created",
				before=before,
				after=after,
			)
		messages.success(request, "Imported POS report readings, fuel sales, and mapped cash-up values.")
		return redirect(
			f"{reverse('fuel-reading-entry', args=[site.slug, 'electronic-readings'])}"
			f"?date={business_date.isoformat()}&shift={shift_label}"
		)

	upload = request.FILES.get("report_pdf")
	shift_label = request.POST.get("shift_label", "")
	context["selected_shift"] = shift_label
	if shift_label not in shift_names:
		context["error"] = "Select a shift for this report."
		return render(request, "ledger/fuel_report_import.html", context)
	if upload is None or not upload.name.lower().endswith(".pdf"):
		context["error"] = "Choose a PDF Business Analysis Report."
		return render(request, "ledger/fuel_report_import.html", context)
	if upload.size > 10 * 1024 * 1024:
		context["error"] = "The PDF must be 10 MB or smaller."
		return render(request, "ledger/fuel_report_import.html", context)
	if upload.read(5) != b"%PDF-":
		context["error"] = "The selected file does not appear to be a PDF."
		return render(request, "ledger/fuel_report_import.html", context)
	upload.seek(0)
	try:
		report = parse_pdf(upload)
	except ReportParseError as exc:
		context["error"] = str(exc)
		return render(request, "ledger/fuel_report_import.html", context)
	if not _pos_report_site_matches(site, report.get("site_name")):
		context["error"] = "The POS report belongs to a different site. Import it from the matching site."
		return render(request, "ledger/fuel_report_import.html", context)
	if report["tank_readings"] and _site_uses_fuel_reading(site, "tank-reading") and not _can_access_site_form(request.user, site, "tank-reading"):
		return HttpResponseForbidden("This report contains tank readings, but your account or site is not configured to import them.")
	if report["period_to"] < report["period_from"] or report["period_to"].date() != report["business_date"]:
		context["error"] = "The report period is invalid or spans multiple business dates."
		return render(request, "ledger/fuel_report_import.html", context)
	if report["business_date"] > timezone.localdate():
		context["error"] = "Reports dated in the future cannot be imported."
		return render(request, "ledger/fuel_report_import.html", context)
	if report["business_date"] != selected_date:
		context["error"] = "The PDF report date does not match the business date selected on the dashboard."
		return render(request, "ledger/fuel_report_import.html", context)

	upload.seek(0)
	attachment = POSReportAttachment(
		site=site,
		business_date=report["business_date"],
		shift_label=shift_label,
		uploaded_by=request.user,
	)
	attachment.full_clean()
	attachment.save()
	attachment.pdf.save(upload.name, upload, save=True)
	serializable_report = {
		"site_id": site.pk,
		"site_name": report.get("site_name", ""),
		"report_format": report.get("report_format", "business_analysis"),
		"pos_shift_number": report.get("pos_shift_number"),
		"attachment_id": attachment.pk,
		"business_date": report["business_date"].isoformat(),
		"period_from": report["period_from"].isoformat(sep=" "),
		"period_to": report["period_to"].isoformat(sep=" "),
		"nozzles": [
			{
				**{key: str(value) if isinstance(value, Decimal) else value for key, value in row.items()},
				"calculated_difference": str(row["closing"] - row["opening"]),
			}
			for row in report["nozzles"]
		],
		"fuel_sales": [
			{"grade": row["grade"], "litres": str(row["litres"])}
			for row in report["fuel_sales"]
		],
		"mechanical_nozzles": [
			{
				**{key: str(value) if isinstance(value, Decimal) else value for key, value in row.items()},
				"calculated_difference": str(row["closing"] - row["opening"]),
			}
			for row in report.get("mechanical_nozzles", [])
		],
		"tank_readings": [
			{
				"row": row["row"],
				"grade": row["grade"],
				"grade_index": row["grade_index"],
				"opening": str(row["opening"]),
				"closing": str(row["closing"]),
			}
			for row in report["tank_readings"]
		],
		"cash_up": {
			key: str(value) if value is not None else None
			for key, value in report["cash_up"].items()
		},
		"warnings": report.get("warnings", []),
	}
	context.update(_report_review_context(site, serializable_report, shift_label))
	return render(request, "ledger/fuel_report_import.html", context)


@login_required
def fuel_reading_entry(request, slug, reading_type):
	form_label = FUEL_READING_FORM_LABELS.get(reading_type)
	if form_label is None:
		raise Http404
	site = request.current_site
	if not _site_uses_fuel_reading(site, reading_type):
		raise Http404
	if not _can_access_site_form(request.user, site, reading_type):
		return HttpResponseForbidden("Your account cannot access this form at this site.")
	selected_date, _ = _selected_business_date(request)
	shift_label = request.POST.get("shift_label") or request.GET.get("shift", "")
	if shift_label not in site.get_shift_names():
		return redirect(f"{reverse('site-dashboard', args=[site.slug])}?date={selected_date.isoformat()}")
	tanks = list(site.tanks.prefetch_related("nozzles").order_by("name"))
	nozzles = [(tank, nozzle) for tank in tanks for nozzle in tank.nozzles.all()]
	reading = DailyFuelReading.objects.filter(
		site=site,
		business_date=selected_date,
		shift_label=shift_label,
	).first()
	previous_reading = None
	if reading_type in {"tank-reading", "mechanical-readings", "electronic-readings"}:
		previous_reading = _previous_daily_reading(site, selected_date, shift_label, reading_type)
	previous_tank_readings = {}
	previous_nozzle_readings = {}
	if previous_reading is not None:
		previous_tank_readings = {
			item.tank_id: (item.tank.product, item.dip_litres)
			for item in previous_reading.tank_readings.select_related("tank")
		}
		previous_field = {
			"mechanical-readings": "mechanical_reading",
			"electronic-readings": "electronic_reading",
		}.get(reading_type)
		if previous_field:
			previous_nozzle_readings = {
				item.nozzle_id: getattr(item, previous_field)
				for item in previous_reading.nozzle_readings.all()
				if getattr(item, previous_field) is not None
			}
	previous_tank_values = {}
	initial_tank_readings = {}
	opening_tank_readings = {}
	initial_nozzle_readings = {}
	opening_nozzle_readings = {}
	existing_nozzle_readings = {}
	if reading:
		initial_tank_readings = {
			item.tank_id: {"dip_litres": item.dip_litres, "depth_cm": item.depth_cm}
			for item in reading.tank_readings.all()
		}
		opening_tank_readings = {
			item.tank_id: item.opening_dip_litres
			for item in reading.tank_readings.all()
			if item.opening_dip_litres is not None
		}
		existing_nozzle_readings = {
			item.nozzle_id: item
			for item in reading.nozzle_readings.all()
		}
		if reading_type in {"mechanical-readings", "electronic-readings"}:
			reading_type_field = "mechanical_reading" if reading_type == "mechanical-readings" else "electronic_reading"
			opening_field = "mechanical_opening_reading" if reading_type == "mechanical-readings" else "electronic_opening_reading"
			initial_nozzle_readings = {
				nozzle_id: getattr(item, reading_type_field)
				for nozzle_id, item in existing_nozzle_readings.items()
				if getattr(item, reading_type_field) is not None
			}
			opening_nozzle_readings = {
				nozzle_id: getattr(item, opening_field)
				for nozzle_id, item in existing_nozzle_readings.items()
				if getattr(item, opening_field) is not None
			}
	previous_tank_values = {
		tank_id: dip_litres
		for tank_id, (product, dip_litres) in previous_tank_readings.items()
		if any(tank.pk == tank_id and product.strip().casefold() == tank.product.strip().casefold() for tank in tanks)
	}
	for tank_id, opening_reading in opening_tank_readings.items():
		previous_tank_values.setdefault(tank_id, opening_reading)
	for nozzle_id, opening_reading in opening_nozzle_readings.items():
		previous_nozzle_readings.setdefault(nozzle_id, opening_reading)
	initial = {"business_date": selected_date, "shift_label": shift_label}
	form_class = {
		"tank-reading": TankReadingForm,
		"fuel-sales": FuelSalesForm,
		"mechanical-readings": MechanicalReadingForm,
		"electronic-readings": ElectronicReadingForm,
	}[reading_type]
	if reading_type == "fuel-sales":
		products = _site_fuel_products(tanks)
		form = form_class(
			site,
			products,
			data=request.POST if request.method == "POST" else None,
			initial=initial,
			initial_readings=reading.fuel_sales if reading else {},
		)
	else:
		form = form_class(
			site,
			data=request.POST if request.method == "POST" else None,
			initial=initial,
			initial_readings=initial_tank_readings if reading_type == "tank-reading" else initial_nozzle_readings,
			previous_readings=previous_tank_values if reading_type == "tank-reading" else previous_nozzle_readings,
			opening_readings=opening_tank_readings if reading_type == "tank-reading" else opening_nozzle_readings,
		)
	if request.method == "POST" and form.is_valid():
		fields = form.tank_fields if reading_type == "tank-reading" else form.product_fields if reading_type == "fuel-sales" else form.nozzle_fields
		if not fields:
			message = "Configure tanks with products for this site before entering fuel sales." if reading_type == "fuel-sales" else "Configure the relevant tanks or nozzles for this site before entering readings."
			form.add_error(None, message)
		else:
			if reading_type == "tank-reading":
				before = {
					str(item.tank_id): {
						"opening_dip_litres": str(item.opening_dip_litres) if item.opening_dip_litres is not None else None,
						"dip_litres": str(item.dip_litres),
						"depth_cm": str(item.depth_cm) if item.depth_cm is not None else None,
					}
					for item in reading.tank_readings.all()
				} if reading else {}
			elif reading_type == "fuel-sales":
				before = dict(reading.fuel_sales) if reading else {}
			else:
				field_name = "mechanical_reading" if reading_type == "mechanical-readings" else "electronic_reading"
				before = {
					str(nozzle_id): str(getattr(item, field_name))
					for nozzle_id, item in existing_nozzle_readings.items()
					if getattr(item, field_name) is not None
				}
			with transaction.atomic():
				if reading is None:
					reading = DailyFuelReading(
						site=site,
						business_date=form.cleaned_data["business_date"],
						shift_label=shift_label,
						created_by=request.user,
						updated_by=request.user,
					)
					reading.full_clean()
					reading.save()
				else:
					reading.updated_by = request.user
					reading.full_clean()
					reading.save(update_fields=["updated_by", "updated_at"])
				if reading_type == "tank-reading":
					for tank, dip_field_name, depth_field_name, capacity_field_name in form.tank_fields:
						defaults = {
							"dip_litres": form.cleaned_data[dip_field_name],
							"depth_cm": form.cleaned_data[depth_field_name],
						}
						if tank.pk not in previous_tank_values:
							opening_field_name = form.opening_field_names[tank.pk]
							defaults["opening_dip_litres"] = form.cleaned_data[opening_field_name]
						dip_reading = TankDipReading.objects.filter(daily_reading=reading, tank=tank).first()
						if dip_reading is None:
							dip_reading = TankDipReading(daily_reading=reading, tank=tank)
						for field_name, value in defaults.items():
							setattr(dip_reading, field_name, value)
						dip_reading.full_clean()
						dip_reading.save()
				elif reading_type == "fuel-sales":
					reading.fuel_sales = {
						product: str(form.cleaned_data[field_name] or 0)
						for product, field_name in form.product_fields
					}
					reading.save(update_fields=["fuel_sales", "updated_by", "updated_at"])
				else:
					field_name = "mechanical_reading" if reading_type == "mechanical-readings" else "electronic_reading"
					opening_field = "mechanical_opening_reading" if field_name == "mechanical_reading" else "electronic_opening_reading"
					other_field = "electronic_reading" if field_name == "mechanical_reading" else "mechanical_reading"
					for tank, nozzle, form_field in form.nozzle_fields:
						previous = existing_nozzle_readings.get(nozzle.pk)
						defaults = {
							field_name: form.cleaned_data[form_field],
							other_field: getattr(previous, other_field) if previous else None,
						}
						if nozzle.pk not in previous_nozzle_readings:
							baseline_form_field = form.opening_field_names[nozzle.pk]
							defaults[opening_field] = form.cleaned_data[baseline_form_field]
						nozzle_reading = NozzleFuelReading.objects.filter(daily_reading=reading, nozzle=nozzle).first()
						if nozzle_reading is None:
							nozzle_reading = NozzleFuelReading(daily_reading=reading, nozzle=nozzle)
						for field_name, value in defaults.items():
							setattr(nozzle_reading, field_name, value)
						nozzle_reading.full_clean()
						nozzle_reading.save()
			if reading_type == "tank-reading":
				after = {
					str(item.tank_id): {
						"opening_dip_litres": str(item.opening_dip_litres) if item.opening_dip_litres is not None else None,
						"dip_litres": str(item.dip_litres),
						"depth_cm": str(item.depth_cm) if item.depth_cm is not None else None,
					}
					for item in reading.tank_readings.all()
				}
			elif reading_type == "fuel-sales":
				after = dict(reading.fuel_sales)
			else:
				opening_field = "mechanical_opening_reading" if field_name == "mechanical_reading" else "electronic_opening_reading"
				after = {
					str(item.nozzle_id): {
						"opening_reading": str(getattr(item, opening_field)) if getattr(item, opening_field) is not None else None,
						"reading": str(getattr(item, field_name)),
					}
					for item in reading.nozzle_readings.all()
					if getattr(item, field_name) is not None
				}
			_record_audit(
				site,
				request.user,
				form_label,
				f"{selected_date.isoformat()} / {shift_label}",
				"updated" if before else "created",
				before=before,
				after=after,
			)
			available_reading_types = _site_fuel_reading_types(site)
			current_position = available_reading_types.index(reading_type)
			next_reading_type = (
				available_reading_types[current_position + 1]
				if current_position + 1 < len(available_reading_types)
				else None
			)
			requested_next_form = request.POST.get("next_form", "")
			if requested_next_form not in available_reading_types or requested_next_form == reading_type:
				requested_next_form = ""
			return _fuel_workflow_redirect(
				request,
				site,
				form.cleaned_data["business_date"],
				form.cleaned_data["shift_label"],
				reading_type,
				form_label,
				request.POST.get("save_mode", "tab"),
				requested_next_form or next_reading_type,
				stay_on_continue=not bool(requested_next_form),
			)
	if reading_type == "tank-reading":
		field_rows = [
			{
				"tank": tank,
				"dip": form[dip_field_name],
				"depth": form[depth_field_name],
				"capacity": form[capacity_field_name],
				"previous": previous_tank_values.get(tank.pk),
				"opening": form[form.opening_field_names[tank.pk]],
				"difference": _tank_reading_difference(
					previous_tank_values.get(tank.pk)
					if previous_tank_values.get(tank.pk) is not None
					else form[form.opening_field_names[tank.pk]].value(),
					form[dip_field_name].value(),
				),
			}
			for tank, dip_field_name, depth_field_name, capacity_field_name in form.tank_fields
		]
	elif reading_type == "fuel-sales":
		field_rows = [(product, form[field_name]) for product, field_name in form.product_fields]
	else:
		field_rows = [
			{
				"tank": tank,
				"nozzle": nozzle,
				"reading": form[field_name],
				"previous": previous_nozzle_readings.get(nozzle.pk),
				"opening": form[form.opening_field_names[nozzle.pk]],
				"difference": _fuel_reading_difference(
					previous_nozzle_readings.get(nozzle.pk)
					if previous_nozzle_readings.get(nozzle.pk) is not None
					else form[form.opening_field_names[nozzle.pk]].value(),
					form[field_name].value(),
				),
			}
			for tank, nozzle, field_name in form.nozzle_fields
		]
	return render(request, "ledger/fuel_reading_form.html", {
		"site": site,
		"selected_date": selected_date,
		"shift_label": shift_label,
		"reading_type": reading_type,
		"form_label": form_label,
		"form": form,
		"field_rows": field_rows,
		"is_tank_reading": reading_type == "tank-reading",
		"is_fuel_sales": reading_type == "fuel-sales",
		"previous_reading": previous_reading,
		"history_key": reading_type,
		"fuel_reading_forms": [
			{"key": key, "label": label}
			for key, label in FUEL_READING_FORM_LABELS.items()
			if _site_uses_fuel_reading(site, key)
		],
		"active_reading_type": reading_type,
		"next_form": request.POST.get("next_form", "") if request.method == "POST" else "",
	})


def _site_fuel_products(tanks):
	products = {}
	for tank in tanks:
		product = tank.product.strip()
		if product:
			products.setdefault(product.casefold(), product)
	return list(products.values())


def _previous_daily_reading(site, selected_date, shift_label, reading_type):
	shift_names = site.get_shift_names()
	if shift_label not in shift_names:
		return None
	query = DailyFuelReading.objects.filter(
		site=site,
		business_date__gte=selected_date - timedelta(days=365),
		business_date__lte=selected_date,
	)
	if reading_type == "tank-reading":
		query = query.filter(tank_readings__isnull=False)
	elif reading_type == "mechanical-readings":
		query = query.filter(nozzle_readings__mechanical_reading__isnull=False)
	else:
		query = query.filter(nozzle_readings__electronic_reading__isnull=False)
	shift_order = {name: index for index, name in enumerate(shift_names)}
	current_order = shift_order[shift_label]
	candidates = query.distinct().prefetch_related("tank_readings__tank", "nozzle_readings")
	for candidate in sorted(
		candidates,
		key=lambda item: (item.business_date, shift_order.get(item.shift_label, -1)),
		reverse=True,
	):
		if candidate.business_date == selected_date and shift_order.get(candidate.shift_label, -1) >= current_order:
			continue
		return candidate
	return None


def _fuel_reading_difference(previous, current):
	if previous in (None, "") or current in (None, ""):
		return None
	try:
		return Decimal(str(current)) - Decimal(str(previous))
	except (ArithmeticError, TypeError, ValueError):
		return None


def _tank_reading_difference(previous, current):
	return _fuel_reading_difference(current, previous)


def _daily_reading_snapshot(reading):
	return {
		"fuel_sales": dict(reading.fuel_sales),
		"tanks": {
			str(item.tank_id): {"name": item.tank.name, "dip_litres": str(item.dip_litres)}
			for item in reading.tank_readings.select_related("tank")
		},
		"nozzles": {
			str(item.nozzle_id): {
				"name": item.nozzle.name,
				"mechanical": str(item.mechanical_reading),
				"electronic": str(item.electronic_reading),
			}
			for item in reading.nozzle_readings.select_related("nozzle")
		},
	}


def _require_site_user_manager(request):
	if not _can_manage_site_users(request.user, request.current_site):
		return HttpResponseForbidden("Your account cannot manage users or groups for this site.")
	return None


def _sync_site_group_members(group):
	if group.django_group_id:
		group.django_group.user_set.set(group.users.all())


@login_required
def site_admin_users(request, slug, user_id=None):
	denied = _require_site_user_manager(request)
	if denied:
		return denied
	site = request.current_site
	request.session["site_admin_site_id"] = site.pk
	if user_id is None:
		admin_url = reverse("site_admin:auth_user_changelist")
	else:
		get_object_or_404(User, pk=user_id, fuel_profile__site=site)
		admin_url = reverse("site_admin:auth_user_change", args=[user_id])
	return redirect(admin_url)


@login_required
def site_admin_user_add(request, slug):
	denied = _require_site_user_manager(request)
	if denied:
		return denied
	request.session["site_admin_site_id"] = request.current_site.pk
	return redirect(reverse("site_admin:auth_user_add"))


@login_required
def site_admin_groups(request, slug, group_id=None):
	denied = _require_site_user_manager(request)
	if denied:
		return denied
	site = request.current_site
	request.session["site_admin_site_id"] = site.pk
	if group_id is None:
		admin_url = reverse("site_admin:auth_group_changelist")
	else:
		get_object_or_404(SiteGroup, pk=group_id, site=site)
		admin_url = reverse("site_admin:auth_group_change", args=[group_id])
	return redirect(admin_url)


def _site_user_snapshot(user):
	profile = user.fuel_profile
	return {
		"username": user.username,
		"name": user.get_full_name(),
		"email": user.email,
		"is_active": user.is_active,
		"groups": list(user.fuel_site_groups.order_by("name").values_list("name", flat=True)),
		"phone_number": profile.phone_number,
		"form_permissions": list(profile.form_permissions),
		"can_configure": profile.can_configure,
		"can_manage_users": profile.can_manage_users,
	}


@login_required
def site_users(request, slug):
	denied = _require_site_user_manager(request)
	if denied:
		return denied
	site = request.current_site
	users = User.objects.filter(fuel_profile__site=site).prefetch_related("fuel_site_groups").order_by("username")
	groups = SiteGroup.objects.filter(site=site).prefetch_related("users").order_by("name")
	return render(request, "ledger/site_users.html", {"site": site, "users": users, "groups": groups})


@login_required
def site_user_create(request, slug):
	denied = _require_site_user_manager(request)
	if denied:
		return denied
	request.session["site_admin_site_id"] = request.current_site.pk
	return redirect(reverse("site_admin:auth_user_add"))


@login_required
def site_user_edit(request, slug, user_id):
	denied = _require_site_user_manager(request)
	if denied:
		return denied
	get_object_or_404(User, pk=user_id, fuel_profile__site=request.current_site)
	request.session["site_admin_site_id"] = request.current_site.pk
	return redirect(reverse("site_admin:auth_user_change", args=[user_id]))


@login_required
def site_groups(request, slug):
	denied = _require_site_user_manager(request)
	if denied:
		return denied
	site = request.current_site
	if request.method == "POST":
		form = SiteGroupForm(site, request.POST)
		if form.is_valid():
			group = form.save(commit=False)
			group.site = site
			group.form_permissions = form.cleaned_data["form_permissions"]
			group.save()
			form.save_m2m()
			_sync_site_group_members(group)
			_record_audit(site, request.user, "Site group", group.name, "created", after={
				"users": list(group.users.values_list("username", flat=True)),
				"form_permissions": group.form_permissions,
			})
			messages.success(request, f"Group {group.name} saved.")
			return redirect("site-groups", slug=site.slug)
	else:
		form = SiteGroupForm(site)
	return render(request, "ledger/site_groups.html", {
		"site": site,
		"groups": SiteGroup.objects.filter(site=site).prefetch_related("users"),
		"form": form,
	})


@login_required
def site_group_edit(request, slug, group_id):
	denied = _require_site_user_manager(request)
	if denied:
		return denied
	site = request.current_site
	group = get_object_or_404(SiteGroup, pk=group_id, site=site)
	form = SiteGroupForm(site, request.POST or None, instance=group)
	if request.method == "POST" and form.is_valid():
		before = {
			"name": group.name,
			"users": list(group.users.values_list("username", flat=True)),
			"form_permissions": list(group.form_permissions),
		}
		updated_group = form.save(commit=False)
		updated_group.form_permissions = form.cleaned_data["form_permissions"]
		updated_group.save()
		form.save_m2m()
		_sync_site_group_members(updated_group)
		_record_audit(site, request.user, "Site group", updated_group.name, "changed", before=before, after={
			"users": list(updated_group.users.values_list("username", flat=True)),
			"form_permissions": updated_group.form_permissions,
		})
		messages.success(request, f"Group {updated_group.name} updated.")
		return redirect("site-groups", slug=site.slug)
	return render(request, "ledger/site_group_form.html", {"site": site, "form": form, "group": group})


@login_required
def site_history(request, slug):
	site = request.current_site
	events = site.audit_events.filter(origin=SiteAuditEvent.Origin.SITE).select_related("actor")
	return render(request, "ledger/site_history.html", {
		"site": site,
		"events": events,
		"history_rows": _history_rows(events),
	})


@login_required
def site_form_history(request, slug, form_key):
	site = request.current_site
	form_label = FUEL_READING_FORM_LABELS.get(form_key) or SITE_FORM_LABELS.get(form_key)
	if form_label is None:
		raise Http404
	permission_key = form_key
	if form_key in FUEL_READING_FORM_LABELS:
		permission_key = form_key
	if not _can_access_site_form(request.user, site, permission_key):
		return HttpResponseForbidden("Your account cannot access this form history at this site.")
	selected_date, _ = _selected_business_date(request)
	shift_label = request.GET.get("shift", "")
	if shift_label not in site.get_shift_names():
		raise Http404
	object_label = f"{selected_date.isoformat()} / {shift_label}"
	category_filter = [form_label, "Daily Fuel Readings"] if form_key in FUEL_READING_FORM_LABELS else [form_label]
	events = site.audit_events.filter(
		origin=SiteAuditEvent.Origin.SITE,
		category__in=category_filter,
		object_label=object_label,
	).select_related("actor")
	if form_key in FUEL_READING_FORM_LABELS:
		form_url = reverse("fuel-reading-entry", args=[site.slug, form_key])
	else:
		form_url = reverse("blank-site-form", args=[site.slug, form_key])
	form_url = f"{form_url}?date={selected_date.isoformat()}&shift={shift_label}"
	return render(request, "ledger/site_history.html", {
		"site": site,
		"events": events,
		"history_rows": _history_rows(events),
		"form_label": form_label,
		"selected_date": selected_date,
		"shift_label": shift_label,
		"form_url": form_url,
	})


def _history_rows(events):
	rows = []
	for event in events:
		before = event.before if isinstance(event.before, dict) else {}
		after = event.after if isinstance(event.after, dict) else {}
		changed = []
		for key in dict.fromkeys([*before.keys(), *after.keys()]):
			if key in {"totals", "repeat_counts"} or before.get(key) == after.get(key):
				continue
			label = key.replace("_", " ").strip().capitalize()
			if key not in before:
				change = f"{label}: {_history_value(after[key])}"
			elif key not in after:
				change = f"{label} removed"
			else:
				change = f"{label}: {_history_value(before[key])} -> {_history_value(after[key])}"
			changed.append(change)
		description = "; ".join(changed) or event.action.replace("_", " ").capitalize()
		rows.append({"event": event, "description": description})
	return rows


def _history_value(value):
	if isinstance(value, (dict, list)):
		if isinstance(value, dict):
			value = ", ".join(f"{key}: {_history_value(item)}" for key, item in value.items())
		else:
			value = "; ".join(_history_value(item) for item in value)
	return str(value)


@login_required
def entry_list(request, slug):
	site = request.current_site
	entries = ShiftEntry.objects.filter(site=site).select_related("created_by")
	return render(request, "ledger/entry_list.html", {"site": site, "entries": entries})


@login_required
def entry_detail(request, slug, entry_id):
	entry = get_object_or_404(
		ShiftEntry.objects.select_related("created_by"),
		pk=entry_id,
		site=request.current_site,
	)
	sections = {}
	for item in entry.schema_snapshot:
		item["value"] = entry.values.get(item["key"], "")
		sections.setdefault(item["section"], []).append(item)
	return render(request, "ledger/entry_detail.html", {"site": request.current_site, "entry": entry, "sections": sections})
