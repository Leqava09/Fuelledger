from io import BytesIO
import calendar
import json
import os
import re
import tempfile
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch
from html import unescape
from datetime import date, datetime, timedelta

from django.contrib import admin
from django.contrib.auth.models import Group, User
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models.deletion import ProtectedError
from django.test import Client, RequestFactory, SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from ledger.calculations import FormulaError, calculate_values, validate_formula
from ledger.admin import CashUpAdditionalInline, CardMachineInlineForm, ManualShopPointInline, NozzleInlineForm, SiteAdmin, SiteAdminForm, TankInlineForm
from ledger.models import (
    AirtimeSequenceAlert,
    CardMachineBatchSequenceAlert,
    CashUpAdditional,
    CashUpField,
    CashUpShiftRecord,
    DailyFuelReading,
    FuelBooking,
    FuelTransfer,
    FuelReadingSequenceAlert,
    ManualShopPoint,
    Nozzle,
    NozzleFuelReading,
    POSReportAttachment,
    POSShiftSequenceAlert,
    Site,
    SiteAuditEvent,
    SiteGroup,
    SpeedPoint,
    Tank,
    TankDipReading,
    UserProfile,
)
from ledger.middleware import SiteAccessMiddleware
from ledger.views import _pos_report_site_matches


class POSReportSiteMatchingTests(SimpleTestCase):
    def test_site_matches_trading_as_name_in_either_configuration(self):
        trading_name = "Texan Roodeplaat"
        full_name = "Erius Olie BK t/a Texan Roodeplaat"

        self.assertTrue(_pos_report_site_matches(Site(name=trading_name), full_name))
        self.assertTrue(_pos_report_site_matches(Site(name=full_name), trading_name))
        self.assertTrue(_pos_report_site_matches(Site(name=full_name), full_name))

    def test_shared_legal_name_does_not_match_a_different_trading_site(self):
        site = Site(name="Erius Olie BK t/a Texan Roodeplaat")

        self.assertFalse(_pos_report_site_matches(site, "Erius Olie BK t/a Texan Meyerton"))
        self.assertFalse(_pos_report_site_matches(Site(name="Erius Olie BK"), "Erius Olie BK t/a Texan Roodeplaat"))


class CalculationTests(TestCase):
    def test_calculated_cash_difference_treats_blank_optional_values_as_zero(self):
        fields = [
            CashUpField(key="cash", field_type=CashUpField.FieldType.MONEY),
            CashUpField(key="pos", field_type=CashUpField.FieldType.MONEY),
            CashUpField(key="difference", field_type=CashUpField.FieldType.CALCULATED, formula="cash - pos"),
        ]

        values = calculate_values(fields, {"cash": "100.00", "pos": "78.25"})

        self.assertEqual(values["difference"], "21.75")

    def test_divide_by_zero_raises_formula_error(self):
        fields = [
            CashUpField(key="a", field_type=CashUpField.FieldType.MONEY),
            CashUpField(key="b", field_type=CashUpField.FieldType.MONEY),
            CashUpField(key="c", field_type=CashUpField.FieldType.MONEY),
            CashUpField(key="total", field_type=CashUpField.FieldType.CALCULATED, formula="a / b + c"),
        ]

        with self.assertRaises(FormulaError):
            calculate_values(fields, {"a": "1", "b": "0", "c": "2"})

    def test_calculated_values_are_recomputed_and_rounded_before_reuse(self):
        fields = [
            CashUpField(key="amount", field_type=CashUpField.FieldType.MONEY),
            CashUpField(key="third", field_type=CashUpField.FieldType.CALCULATED, formula="amount / 3"),
            CashUpField(key="tripled", field_type=CashUpField.FieldType.CALCULATED, formula="third * 3"),
        ]

        values = calculate_values(fields, {"amount": "1", "third": "999", "tripled": "999"})

        self.assertEqual(values["third"], "0.33")
        self.assertEqual(values["tripled"], "0.99")

    def test_required_blank_input_raises_formula_error(self):
        fields = [
            CashUpField(key="amount", label="Amount", field_type=CashUpField.FieldType.MONEY, required=True),
            CashUpField(key="total", field_type=CashUpField.FieldType.CALCULATED, formula="amount + 1"),
        ]

        with self.assertRaisesRegex(FormulaError, "Amount is required"):
            calculate_values(fields, {"amount": ""})

    def test_formula_rejects_python_calls(self):
        with self.assertRaises(FormulaError):
            validate_formula("__import__('os')", ["cash"])

    def test_formula_rejects_boolean_constants(self):
        with self.assertRaises(FormulaError):
            validate_formula("True", [])


class FirstHQUserSetupTests(TestCase):
    def test_first_hq_user_can_be_created_only_once_from_empty_user_table(self):
        login_page = self.client.get(reverse("login"))
        self.assertContains(login_page, "Add first-time user")

        response = self.client.post(reverse("first-hq-user-setup"), {
            "username": "initial-hq-user",
            "first_name": "Head",
            "last_name": "Office",
            "email": "hq@example.com",
            "password1": "Strong-First-HQ-Setup-8472!",
            "password2": "Strong-First-HQ-Setup-8472!",
        })

        self.assertRedirects(response, reverse("hq-dashboard"), fetch_redirect_response=False)
        user = User.objects.get(username="initial-hq-user")
        self.assertTrue(user.is_staff)
        self.assertFalse(user.is_superuser)
        self.assertEqual(user.fuel_profile.role, UserProfile.Role.HQ)
        self.assertIsNone(user.fuel_profile.site)
        self.assertEqual(self.client.get(reverse("hq-dashboard")).status_code, 200)
        self.assertNotContains(self.client.get(reverse("login")), "Add first-time user")
        self.assertEqual(self.client.get(reverse("first-hq-user-setup")).status_code, 404)

    def test_first_hq_setup_is_unavailable_if_any_user_already_exists(self):
        User.objects.create_user(username="existing-account", password="test-pass-123")

        self.assertNotContains(self.client.get(reverse("login")), "Add first-time user")
        self.assertEqual(self.client.get(reverse("first-hq-user-setup")).status_code, 404)
        self.assertEqual(self.client.post(reverse("first-hq-user-setup")).status_code, 404)


class UserActivityTrackingTests(TestCase):
    def test_activity_updates_on_later_request_without_another_login(self):
        user = User.objects.create_user(username="activity-user", password="test-pass-123")
        site = Site.objects.create(name="Activity Site")
        profile = UserProfile.objects.create(user=user, role=UserProfile.Role.SITE, site=site)
        middleware = SiteAccessMiddleware(lambda request: None)
        request = RequestFactory().get("/")
        request.user = user
        first_activity = datetime(2026, 12, 1, 8, 0, tzinfo=timezone.get_current_timezone())

        with patch("ledger.middleware.timezone.now", return_value=first_activity):
            middleware(request)

        profile.refresh_from_db()
        self.assertEqual(profile.last_activity_at, first_activity)

        request = RequestFactory().get("/")
        request.user = user
        later_activity = datetime(2026, 12, 4, 9, 30, tzinfo=timezone.get_current_timezone())
        with patch("ledger.middleware.timezone.now", return_value=later_activity):
            middleware(request)

        profile.refresh_from_db()
        self.assertEqual(profile.last_activity_at, later_activity)

        user_admin = admin.site._registry[User]
        self.assertEqual(user_admin.list_display[4:6], ("is_staff", "last_activity"))
        self.assertEqual(user_admin.last_activity(user), "2026-12-04 09:30:00")

    def test_activity_is_tracked_for_superuser_without_a_profile(self):
        user = User.objects.create_superuser(
            username="activity-superuser",
            password="test-pass-123",
            email="activity-superuser@example.com",
        )
        request = RequestFactory().get("/")
        request.user = user
        activity = datetime(2026, 12, 4, 9, 30, tzinfo=timezone.get_current_timezone())

        with patch("ledger.middleware.timezone.now", return_value=activity):
            SiteAccessMiddleware(lambda request: None)(request)

        profile = UserProfile.objects.get(user=user)
        self.assertEqual(profile.role, UserProfile.Role.HQ)
        self.assertEqual(profile.last_activity_at, activity)


class SiteConfigurationAdminTests(TestCase):
    def test_site_admin_exposes_airtime_toggle(self):
        admin_user = User.objects.create_superuser(
            username="airtime-option-admin",
            password="admin-test-password",
            email="airtime-option-admin@example.com",
        )
        client = Client()
        client.force_login(admin_user)

        response = client.get(reverse("admin:ledger_site_add"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Cash-up options")
        self.assertContains(response, 'name="use_airtime"')

    def test_admin_login_page_is_available_to_anonymous_users(self):
        response = self.client.get(reverse("admin:login"))

        self.assertEqual(response.status_code, 200)

    def test_admin_home_redirects_to_hq_home(self):
        admin_user = User.objects.create_superuser(username="home-admin", password="test-pass-123", email="home-admin@example.com")
        client = Client()
        client.force_login(admin_user)

        response = client.get(reverse("admin:index"))

        self.assertRedirects(response, reverse("hq-dashboard"), fetch_redirect_response=False)

    def test_grappelli_site_form_contains_contact_fields_and_nested_tank_nozzle_inlines(self):
        admin_user = User.objects.create_superuser(username="admin", password="test-pass-123", email="admin@example.com")
        client = Client()
        client.force_login(admin_user)

        response = client.get(reverse("admin:ledger_site_add"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Address")
        self.assertContains(response, "Contact email")
        self.assertContains(response, "Contact Number")
        self.assertContains(response, "Currency")
        self.assertContains(response, "Site picture")
        self.assertContains(response, 'name="image"')
        self.assertContains(response, "Manager name")
        self.assertContains(response, "Site Name")
        self.assertContains(response, "Amount of shifts")
        self.assertContains(response, "Readings used by site")
        for field_name in ("use_tank_readings", "use_fuel_sales", "use_mechanical_readings", "use_electronic_readings", "use_airtime"):
            self.assertContains(response, f'name="{field_name}"')
        self.assertContains(response, "Tanks")
        self.assertContains(response, "Tank capacity (L)")
        self.assertContains(response, "Nozzles")
        self.assertNotContains(response, "EFT/Driveway")
        self.assertContains(response, "Card Machines")
        self.assertContains(response, "Card Machine no/ID")
        self.assertContains(response, "Card Machine Serial No")
        self.assertContains(response, "Cash up additional")
        self.assertContains(response, "nested_admin")
        self.assertContains(response, "site_shift_selector.js")
        self.assertContains(response, "fuel-tanks-inline")
        self.assertContains(response, "fuel-manual-shop-inline")
        self.assertContains(response, "fuel-cash-up-additional-inline")
        html = response.content.decode()
        self.assertNotIn('id="id_slug"', html)
        field_positions = [html.index(f'id="id_{field}"') for field in ("manager_name", "contact_number", "contact_email", "address")]
        self.assertEqual(field_positions, sorted(field_positions))
        for field_name in ("name", "manager_name", "contact_number", "contact_email"):
            self.assertIn("width: 50%", html[html.index(f'id="id_{field_name}"') - 300:html.index(f'id="id_{field_name}"') + 300])

    def test_hq_user_admin_uses_standard_user_permissions_without_fuelledger_inline(self):
        admin_user = User.objects.create_superuser(username="permission-admin", password="test-pass-123", email="permission-admin@example.com")
        site = Site.objects.create(name="Permission Admin Site")
        site_user = User.objects.create_user(username="permission-site-user", password="test-pass-123")
        UserProfile.objects.create(user=site_user, role=UserProfile.Role.SITE, site=site)
        client = Client()
        client.force_login(admin_user)

        response = client.get(reverse("admin:auth_user_change", args=[site_user.pk]))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "User permissions")
        self.assertContains(response, "selectfilter")
        self.assertNotContains(response, "FuelLedger permissions")
        self.assertNotContains(response, "FuelLedger access")

    def test_site_user_form_exposes_standard_user_permissions(self):
        site = Site.objects.create(name="Site Permissions Test")
        admin_user = User.objects.create_user(username="site-permission-admin", password="test-pass-123")
        UserProfile.objects.create(user=admin_user, role=UserProfile.Role.HQ)
        client = Client()
        client.force_login(admin_user)

        response = client.get(reverse("site-user-create", args=[site.slug]))

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], reverse("site_admin:auth_user_add"))

    def test_hq_and_site_users_include_phone_number_field(self):
        admin_user = User.objects.create_superuser(username="phone-admin", password="test-pass-123", email="phone-admin@example.com")
        site = Site.objects.create(name="Phone Field Site")
        site_user = User.objects.create_user(username="phone-site-user", password="test-pass-123")
        UserProfile.objects.create(user=site_user, role=UserProfile.Role.SITE, site=site)
        client = Client()
        client.force_login(admin_user)

        admin_response = client.get(reverse("admin:auth_user_change", args=[site_user.pk]))
        self.assertEqual(admin_response.status_code, 200)
        self.assertContains(admin_response, "Phone number")

        site_user_admin = User.objects.create_user(username="site-phone-admin", password="test-pass-123")
        UserProfile.objects.create(user=site_user_admin, role=UserProfile.Role.HQ)
        client.force_login(site_user_admin)
        site_response = client.get(reverse("site-user-create", args=[site.slug]))
        self.assertEqual(site_response.status_code, 302)
        self.assertEqual(site_response["Location"], reverse("site_admin:auth_user_add"))

    def test_site_registration_contains_currency_and_cash_up_additional_inline(self):
        admin_user = User.objects.create_superuser(username="currency-admin", password="test-pass-123", email="currency-admin@example.com")
        client = Client()
        client.force_login(admin_user)

        response = client.get(reverse("admin:ledger_site_add"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Currency")
        self.assertContains(response, "Cash up additional")
        self.assertEqual(SiteAdmin.fieldsets[-1][0], "Address")
        self.assertEqual(SiteAdminForm().fields["currency"].max_length, 5)
        self.assertEqual(SiteAdminForm().fields["currency"].required, False)
        self.assertEqual(SiteAdminForm().fields["currency"].widget.attrs["style"], "width: 6ch; max-width: 100%;")
        self.assertIsNone(CashUpAdditionalInline.max_num)
        self.assertEqual(CashUpAdditionalInline.extra, 0)
        self.assertEqual(CashUpAdditionalInline.fields, ("additional_field",))
        self.assertEqual(CashUpAdditional._meta.get_field("additional_field").max_length, 30)
        self.assertIn("currency", SiteAdmin.list_display)
        html = response.content.decode()
        self.assertLess(html.index("Cash up additional"), html.index('id="id_address"'))
        self.assertLess(html.index("Card Machines"), html.index("Cash up additional"))
        self.assertIn("Add another Cash up additional", html)
        site = Site.objects.create(name="Additional Fields Site")
        CashUpAdditional.objects.create(site=site, additional_field="Till variance")
        CashUpAdditional.objects.create(site=site, additional_field="Manager note")
        self.assertEqual(site.cash_up_additional_fields.count(), 2)
        inline_formset = next(
            inline.formset
            for inline in response.context["inline_admin_formsets"]
            if inline.opts.model is CashUpAdditional
        )
        self.assertEqual(len(inline_formset.forms), 0)

    def test_speed_point_is_attached_to_its_site(self):
        site = Site.objects.create(name="Speed Point Test")
        point = SpeedPoint.objects.create(site=site, point_id="SP-1", serial_number="SER-001")

        self.assertEqual(site.speed_points.get(), point)
        self.assertEqual(str(point), "SP-1")

    def test_card_machine_fields_are_side_by_side_and_limited(self):
        form = CardMachineInlineForm()

        self.assertEqual(form.fields["point_id"].max_length, 10)
        self.assertEqual(form.fields["point_id"].widget.attrs["size"], 10)
        self.assertEqual(form.fields["serial_number"].max_length, 30)
        self.assertEqual(form.fields["serial_number"].widget.attrs["size"], 30)
        self.assertEqual(ManualShopPointInline.extra, 0)
        self.assertEqual(ManualShopPointInline.fields, ("point_id", "serial_number"))

    def test_manual_shop_points_use_the_same_site_scoped_fields(self):
        site = Site.objects.create(name="Manual Shop Test")
        point = ManualShopPoint.objects.create(site=site, point_id="MS-1", serial_number="MAN-001")

        self.assertEqual(site.manual_shop_points.get(), point)
        self.assertEqual(str(point), "MS-1")

    def test_site_shift_names_match_selected_shift_count(self):
        site = Site.objects.create(name="Shift Test Site")
        for shift_count, expected in (
            (1, ["Day"]),
            (2, ["Day", "Night"]),
            (3, ["Morning", "Afternoon", "Evening"]),
        ):
            site.shift_count = shift_count
            self.assertEqual(list(site.get_shift_names()), expected)

    def test_site_slug_collision_gets_unique_suffix(self):
        first = Site.objects.create(name="Fuel Stop")
        second = Site.objects.create(name="Fuel-Stop")

        self.assertEqual(first.slug, "fuel-stop")
        self.assertEqual(second.slug, "fuel-stop-2")

    def test_tank_and_nozzle_inline_widgets_are_compact_and_labeled(self):
        tank_form = TankInlineForm()
        nozzle_form = NozzleInlineForm()

        self.assertEqual(tank_form.fields["name"].widget.attrs["style"], "width: 145px; max-width: 100%;")
        self.assertEqual(tank_form.fields["product"].widget.attrs["style"], "width: 170px; max-width: 100%;")
        self.assertEqual(nozzle_form.fields["name"].label, "No")
        self.assertEqual(nozzle_form.fields["name"].widget.attrs["style"], "width: 45px; max-width: 100%;")
        self.assertEqual(tank_form.fields["name"].max_length, 70)
        self.assertEqual(tank_form.fields["product"].max_length, 90)
        self.assertEqual(tank_form.fields["capacity_litres"].max_digits, 12)
        self.assertEqual(tank_form.fields["capacity_litres"].widget.attrs["step"], "0.01")
        self.assertEqual(tank_form.fields["import_to_pos"].label, "Import Tank into POS")
        self.assertEqual(nozzle_form.fields["name"].widget.attrs["data-nozzle-number"], "true")
        self.assertIn("js/nozzle_number_input.js", SiteAdmin.Media.js)
        self.assertTrue(all(
            SiteAdminForm().fields[field_name].widget.attrs["style"].startswith("width: 50%;")
            for field_name in ("name", "manager_name", "contact_number", "contact_email")
        ))

    def test_nozzle_inline_form_cleans_numbered_entries(self):
        for entered, expected in (
            ("1", "1"),
            ("Nozzle 1", "1"),
            ("- Nozzle 1", "1"),
            ("niji 78", "78"),
            ("Dispenser Alpha", "Dispenser Alpha"),
        ):
            with self.subTest(entered=entered):
                form = NozzleInlineForm(data={"name": entered})

                self.assertTrue(form.is_valid(), form.errors)
                self.assertEqual(form.cleaned_data["name"], expected)

        empty_nozzle_form = NozzleInlineForm(data={"name": "Nozzle"})
        self.assertFalse(empty_nozzle_form.is_valid())
        self.assertIn("Enter the number only", NozzleInlineForm().fields["name"].help_text)

    def test_tank_heading_does_not_repeat_tank_prefix(self):
        admin_user = User.objects.create_superuser(username="tank-admin", password="test-pass-123", email="tank-admin@example.com")
        site = Site.objects.create(name="Tank Heading Test")
        Tank.objects.create(site=site, name="Tank 1", product="Diesel 50 ppm", capacity_litres="25000.00")
        client = Client()
        client.force_login(admin_user)

        response = client.get(reverse("admin:ledger_site_change", args=[site.pk]))

        self.assertEqual(response.status_code, 200)
        page_text = " ".join(re.sub(r"<[^>]*>", " ", unescape(response.content.decode())).split())
        tank_heading_fragments = re.findall(r".{0,30}Diesel 50 ppm.{0,10}", page_text)
        self.assertTrue("Tank 1 - Diesel 50 ppm" in page_text, repr(tank_heading_fragments))
        self.assertIn('id="id_tanks-0-product"', response.content.decode())
        self.assertIn('id="id_tanks-0-capacity_litres"', response.content.decode())
        self.assertContains(response, "25000.00")

    def test_site_admin_audits_inline_tank_changes(self):
        admin_user = User.objects.create_superuser(username="audit-admin", password="test-pass-123", email="audit-admin@example.com")
        site = Site.objects.create(name="Audit Test Site")
        tank = Tank.objects.create(site=site, name="Tank 1", product="Diesel")
        formset = SimpleNamespace(model=Tank, new_objects=[tank], changed_objects=[], deleted_objects=[], forms=[])
        site_admin = SiteAdmin(Site, admin.site)

        with patch("nested_admin.NestedModelAdmin.save_related"):
            site_admin.save_related(
                SimpleNamespace(user=admin_user),
                SimpleNamespace(instance=site),
                [formset],
                change=True,
            )

        event = SiteAuditEvent.objects.get(site=site, category="Tank")
        self.assertEqual(event.actor, admin_user)
        self.assertEqual(event.action, "created")
        self.assertEqual(event.object_label, str(tank))


class SiteAccessTests(TestCase):
    def setUp(self):
        self.client = Client()
        self.site_one = Site.objects.create(name="Puma Central")
        self.site_two = Site.objects.create(name="Texan North")
        self.site_user = User.objects.create_user(username="cashier", password="test-pass-123")
        UserProfile.objects.create(user=self.site_user, role=UserProfile.Role.SITE, site=self.site_one)
        self.hq_user = User.objects.create_user(username="hq", password="test-pass-123")
        UserProfile.objects.create(user=self.hq_user, role=UserProfile.Role.HQ)

    def test_login_brand_panel_omits_goshen_label_and_uses_centered_layout(self):
        response = self.client.get(reverse("login"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "FuelLedger")
        self.assertContains(response, "login-aside")
        self.assertNotContains(response, "Goshen Food Solutions")

    def test_site_user_is_limited_to_assigned_site_and_cannot_open_hq(self):
        self.client.force_login(self.site_user)

        self.assertEqual(self.client.get(reverse("hq-dashboard")).status_code, 403)
        self.assertEqual(self.client.get(reverse("site-dashboard", args=[self.site_two.slug])).status_code, 403)
        self.assertEqual(self.client.get(reverse("site-dashboard", args=[self.site_one.slug])).status_code, 200)

    def test_site_user_login_redirects_to_assigned_site_even_with_hq_next_url(self):
        response = self.client.post(reverse("login"), {
            "username": "cashier",
            "password": "test-pass-123",
            "next": reverse("hq-dashboard"),
        })

        self.assertRedirects(
            response,
            reverse("site-dashboard", args=[self.site_one.slug]),
            fetch_redirect_response=False,
        )

    def test_hq_user_login_redirects_to_hq_even_with_site_next_url(self):
        response = self.client.post(reverse("login"), {
            "username": "hq",
            "password": "test-pass-123",
            "next": reverse("site-dashboard", args=[self.site_one.slug]),
        })

        self.assertRedirects(response, reverse("hq-dashboard"), fetch_redirect_response=False)

    def test_site_user_cannot_open_admin_even_if_marked_staff(self):
        self.site_user.is_staff = True
        self.site_user.save(update_fields=["is_staff"])
        self.client.force_login(self.site_user)

        self.assertEqual(self.client.get(reverse("admin:index")).status_code, 403)

    def test_hq_user_can_open_hq_and_any_site(self):
        self.client.force_login(self.hq_user)

        self.site_two.currency = "ZAR"
        self.site_two.manager_name = "Site Manager"
        self.site_two.address = "1 Main Road"
        self.site_two.contact_number = "0123456789"
        self.site_two.contact_email = "site@example.com"
        self.site_two.save(update_fields=["currency", "manager_name", "address", "contact_number", "contact_email"])
        self.assertEqual(self.client.get(reverse("hq-dashboard")).status_code, 200)
        response = self.client.get(reverse("site-dashboard", args=[self.site_two.slug]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, reverse("hq-dashboard"))
        self.assertContains(response, "SITE")
        self.assertNotContains(response, f"SITE NUMBER {self.site_two.pk}")
        self.assertNotContains(response, "ZAR")
        self.assertContains(response, "Site Manager")
        self.assertContains(response, "1 Main Road")
        self.assertContains(response, "0123456789")
        self.assertContains(response, "site@example.com")
        hq_response = self.client.get(reverse("hq-dashboard"))
        self.assertNotContains(hq_response, "ZAR")
        self.assertContains(hq_response, reverse("admin:auth_user_changelist"))
        self.assertContains(hq_response, reverse("admin:auth_group_changelist"))
        self.assertNotContains(hq_response, reverse("site-users", args=[self.site_two.slug]))
        self.assertContains(hq_response, reverse("admin:ledger_site_changelist"))
        self.assertContains(hq_response, "hq-site-card")
        self.assertContains(hq_response, self.site_two.name)
        self.assertEqual(hq_response.content.decode().count(f'class="hq-site-picture-title">{self.site_two.name}</span>'), 1)
        self.assertNotContains(hq_response, f"<h3>{self.site_two.name}</h3>")
        self.assertNotContains(hq_response, f"SITE {self.site_two.pk}")
        self.assertNotContains(hq_response, "Users and groups")
        self.assertNotContains(hq_response, "Latest submissions")
        self.assertEqual(self.client.get(reverse("site-users", args=[self.site_two.slug])).status_code, 200)
        self.assertEqual(self.client.get(reverse("site-groups", args=[self.site_two.slug])).status_code, 200)
        self.assertEqual(self.client.get(reverse("admin:ledger_site_changelist")).status_code, 200)
        self.assertEqual(self.client.get(reverse("admin:ledger_site_change", args=[self.site_two.pk])).status_code, 200)
        self.assertEqual(self.client.get(reverse("admin:auth_user_changelist")).status_code, 200)
        self.assertEqual(self.client.get(reverse("admin:auth_group_changelist")).status_code, 200)
        self.assertEqual(self.client.get(reverse("admin:ledger_site_delete", args=[self.site_two.pk])).status_code, 200)

    def test_uploaded_site_picture_is_displayed_on_its_site_dashboard(self):
        image_file = BytesIO()
        Image.new("RGB", (1, 1), color="teal").save(image_file, format="PNG")
        image_file.seek(0)
        self.client.force_login(self.hq_user)
        with tempfile.TemporaryDirectory() as media_root, override_settings(MEDIA_ROOT=media_root):
            self.site_one.image.save("site.png", SimpleUploadedFile("site.png", image_file.read(), content_type="image/png"))
            response = self.client.get(reverse("site-dashboard", args=[self.site_one.slug]))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "has-site-picture")
        self.assertContains(response, self.site_one.image.url)
        hq_response = self.client.get(reverse("hq-dashboard"))
        self.assertContains(hq_response, f'class="hq-site-picture-title">{self.site_one.name}</span>')

    def test_retired_cashup_form_builder_is_not_available(self):
        self.site_user.fuel_profile.can_configure = True
        self.site_user.fuel_profile.save(update_fields=["can_configure"])
        self.client.force_login(self.site_user)

        self.assertEqual(self.client.get(f"/sites/{self.site_one.slug}/configure/").status_code, 404)

    def test_site_dashboard_has_no_shift_entry_controls(self):
        self.site_user.fuel_profile.can_configure = True
        self.site_user.fuel_profile.save(update_fields=["can_configure"])
        self.client.force_login(self.site_user)

        response = self.client.get(reverse("site-dashboard", args=[self.site_one.slug]))

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Enter shift")
        self.assertNotContains(response, "Recent shifts")
        self.assertNotContains(response, "All records")
        self.assertNotContains(response, "Shift form")
        self.assertNotContains(response, "Configure cash-up fields")
        self.assertEqual(self.client.get(f"/sites/{self.site_one.slug}/entries/new/").status_code, 404)

    def test_site_calendar_defaults_to_today_and_accepts_past_dates(self):
        self.client.force_login(self.site_user)
        today = timezone.localdate()
        selected_date = today - timedelta(days=30)
        url = reverse("site-dashboard", args=[self.site_one.slug])

        today_response = self.client.get(url)
        self.assertEqual(today_response.context["selected_date"], today)
        self.assertContains(today_response, f'value="{today.isoformat()}"')
        self.assertContains(today_response, "site_date_picker.js")
        self.assertNotContains(today_response, "View date")

        past_response = self.client.get(url, {"date": selected_date.isoformat()})
        self.assertEqual(past_response.context["selected_date"], selected_date)
        self.assertNotContains(past_response, f"/sites/{self.site_one.slug}/forms/")

        selected_shift = self.client.get(url, {"date": selected_date.isoformat(), "shift": "Day"})
        for key in ("book-in-fuel",):
            self.assertContains(
                selected_shift,
                f"/sites/{self.site_one.slug}/forms/{key}/?date={selected_date.isoformat()}&amp;shift=Day",
            )
        self.assertContains(selected_shift, f"/sites/{self.site_one.slug}/forms/cash-up/cash/?date={selected_date.isoformat()}&amp;shift=Day")
        self.assertNotContains(selected_shift, f"/sites/{self.site_one.slug}/forms/cash-up/?")
        for reading_type in ("tank-reading", "mechanical-readings", "electronic-readings"):
            self.assertContains(
                selected_shift,
                f"/sites/{self.site_one.slug}/forms/fuel-readings/{reading_type}/?date={selected_date.isoformat()}&amp;shift=Day",
            )

    def test_report_import_dashboard_button_carries_shift_and_obeys_permissions(self):
        self.client.force_login(self.site_user)
        selected_date = timezone.localdate() - timedelta(days=1)
        dashboard_url = reverse("site-dashboard", args=[self.site_one.slug])
        importer_url = reverse("fuel-report-import", args=[self.site_one.slug])

        dashboard = self.client.get(dashboard_url, {"date": selected_date.isoformat(), "shift": "Day"})
        self.assertContains(dashboard, "POS Report Import")
        self.assertContains(
            dashboard,
            f"{importer_url}?date={selected_date.isoformat()}&amp;shift=Day",
        )
        importer = self.client.get(importer_url, {"date": selected_date.isoformat(), "shift": "Day"})
        self.assertEqual(importer.status_code, 200)
        self.assertEqual(importer.context["selected_shift"], "Day")
        self.assertContains(importer, '<option value="Day" selected')
        electronic_readings = self.client.get(
            reverse("fuel-reading-entry", args=[self.site_one.slug, "electronic-readings"]),
            {"date": selected_date.isoformat(), "shift": "Day"},
        )
        self.assertNotContains(electronic_readings, importer_url.split("?")[0])

        profile = self.site_user.fuel_profile
        profile.form_permissions = [
            permission for permission in profile.form_permissions
            if permission != "electronic-readings"
        ]
        profile.save(update_fields=["form_permissions"])
        dashboard_without_permission = self.client.get(
            dashboard_url,
            {"date": selected_date.isoformat(), "shift": "Day"},
        )
        self.assertNotContains(dashboard_without_permission, importer_url)
        self.assertEqual(
            self.client.get(importer_url, {"date": selected_date.isoformat(), "shift": "Day"}).status_code,
            403,
        )

    def test_site_dashboard_shows_forms_only_after_configured_shift_is_selected(self):
        self.site_one.shift_count = 3
        self.site_one.save(update_fields=["shift_count"])
        self.site_user.fuel_profile.can_manage_users = True
        self.site_user.fuel_profile.save(update_fields=["can_manage_users"])
        self.client.force_login(self.site_user)
        selected_date = timezone.localdate() - timedelta(days=1)
        url = reverse("site-dashboard", args=[self.site_one.slug])

        date_page = self.client.get(url, {"date": selected_date.isoformat()})
        self.assertEqual(date_page.status_code, 200)
        for shift in ("Morning", "Afternoon", "Evening"):
              self.assertContains(date_page, shift)
        self.assertNotContains(date_page, f"/sites/{self.site_one.slug}/forms/")

        shift_page = self.client.get(url, {"date": selected_date.isoformat(), "shift": "Morning"})
        self.assertEqual(shift_page.status_code, 200)
        self.assertContains(shift_page, "Morning shift")
        self.assertContains(shift_page, 'id="site-shift"')
        self.assertContains(shift_page, 'name="date"')
        self.assertContains(shift_page, 'option value="Morning" selected')
        dashboard_html = shift_page.content.decode()
        date_workspace_index = dashboard_html.index('<section class="date-workspace"')
        self.assertLess(dashboard_html.index("Users and groups"), date_workspace_index)
        self.assertLess(dashboard_html.index("History"), date_workspace_index)
        for key in ("book-in-fuel",):
            self.assertContains(
                shift_page,
                f"/sites/{self.site_one.slug}/forms/{key}/?date={selected_date.isoformat()}&amp;shift=Morning",
            )
        self.assertContains(shift_page, f"/sites/{self.site_one.slug}/forms/cash-up/cash/?date={selected_date.isoformat()}&amp;shift=Morning")
        self.assertNotContains(shift_page, f"/sites/{self.site_one.slug}/forms/cash-up/?")
        self.assertContains(shift_page, "Fuel Readings")
        for reading_type in ("tank-reading", "mechanical-readings", "electronic-readings"):
            self.assertContains(
                shift_page,
                f"/sites/{self.site_one.slug}/forms/fuel-readings/{reading_type}/?date={selected_date.isoformat()}&amp;shift=Morning",
            )
        self.assertContains(shift_page, "fuel-reading-tab button")
        self.assertNotContains(shift_page, f"/sites/{self.site_one.slug}/forms/daily-fuel-readings/?")
        self.assertLess(shift_page.content.decode().index("Fuel Readings"), shift_page.content.decode().index("Fuel Movements"))
        for form_key in ("book-in-fuel", "transfer-fuel"):
            self.assertContains(
                shift_page,
                f"/sites/{self.site_one.slug}/forms/{form_key}/?date={selected_date.isoformat()}&amp;shift=Morning",
            )

    def test_future_calendar_date_defaults_back_to_today(self):
        self.client.force_login(self.site_user)
        today = timezone.localdate()
        future_date = today + timedelta(days=1)

        response = self.client.get(reverse("site-dashboard", args=[self.site_one.slug]), {"date": future_date.isoformat()})

        self.assertEqual(response.context["selected_date"], today)

    def test_blank_form_page_preserves_date_and_is_site_restricted(self):
        self.client.force_login(self.site_user)
        selected_date = timezone.localdate() - timedelta(days=2)

        form_url = reverse("blank-site-form", args=[self.site_one.slug, "book-in-fuel"])
        response = self.client.get(form_url, {
            "date": selected_date.isoformat(),
            "shift": "Day",
        })

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Book IN Fuel")
        self.assertContains(response, selected_date.strftime("%d %b %Y"))
        self.assertRedirects(
            self.client.get(form_url, {"date": selected_date.isoformat()}),
            f"{reverse('site-dashboard', args=[self.site_one.slug])}?date={selected_date.isoformat()}",
        )
        self.assertEqual(
            self.client.get(reverse("blank-site-form", args=[self.site_two.slug, "book-in-fuel"])).status_code,
            403,
        )

    def test_book_in_fuel_uses_site_tanks_and_saves_selected_date_quantities(self):
        tank = Tank.objects.create(site=self.site_one, name="Tank 1", product="Diesel")
        other_tank = Tank.objects.create(site=self.site_two, name="Tank 2", product="ULP 95")
        selected_date = timezone.localdate() - timedelta(days=3)
        url = reverse("blank-site-form", args=[self.site_one.slug, "book-in-fuel"])
        self.client.force_login(self.site_user)

        shift_url = f"{url}?date={selected_date.isoformat()}&shift=Day"
        page = self.client.get(url, {"date": selected_date.isoformat(), "shift": "Day"})

        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "Tank 1")
        self.assertContains(page, "Diesel")
        self.assertContains(page, "Qty L booked in")
        self.assertContains(page, "Return")
        self.assertContains(page, "Save and Continue")
        self.assertContains(page, "Save and Exit")
        self.assertLess(page.content.decode().index("fuel-workflow-actions"), page.content.decode().index('id="book-in-form"'))
        self.assertContains(page, 'data-workflow-draft-key="book-in-fuel"')
        self.assertContains(page, "data-unsaved-return")
        self.assertGreaterEqual(page.content.decode().count("data-unsaved-return"), 2)
        self.assertContains(
            page,
            f"{reverse('site-form-history', args=[self.site_one.slug, 'book-in-fuel'])}?date={selected_date.isoformat()}&amp;shift=Day",
        )
        self.assertNotContains(page, other_tank.name)

        response = self.client.post(shift_url, {
            "business_date": selected_date.isoformat(),
            "shift_label": "Day",
            "save_mode": "continue",
            "delivery_count": "1",
            "delivery_1_truck_reference": "Truck 1",
            f"delivery_1_tank_{tank.pk}_qty_litres": "1250.50",
        })

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], f"{reverse('blank-site-form', args=[self.site_one.slug, 'book-in-fuel'])}?date={selected_date.isoformat()}&shift=Day&workflow_saved=book-in-fuel")
        booking = FuelBooking.objects.get(site=self.site_one, tank=tank, business_date=selected_date, shift_label="Day")
        self.assertEqual(str(booking.qty_litres), "1250.50")
        self.assertEqual(booking.delivery_number, 1)
        self.assertEqual(booking.truck_reference, "Truck 1")
        reopened = self.client.get(url, {"date": selected_date.isoformat(), "shift": "Day"})
        self.assertContains(reopened, 'value="1250.50"')
        self.assertContains(reopened, 'value="Truck 1"')

    def test_book_in_fuel_records_are_independent_per_shift(self):
        self.site_one.shift_count = 2
        self.site_one.save(update_fields=["shift_count"])
        tank = Tank.objects.create(site=self.site_one, name="Tank 1", product="Diesel")
        selected_date = timezone.localdate() - timedelta(days=2)
        url = reverse("blank-site-form", args=[self.site_one.slug, "book-in-fuel"])
        self.client.force_login(self.site_user)

        for shift, quantity in (("Day", "100.00"), ("Night", "200.00")):
            shift_url = f"{url}?date={selected_date.isoformat()}&shift={shift}"
            response = self.client.post(shift_url, {
                "business_date": selected_date.isoformat(),
                "shift_label": shift,
                "delivery_count": "1",
                f"delivery_1_tank_{tank.pk}_qty_litres": quantity,
            })
            self.assertEqual(response.status_code, 302)

        bookings = FuelBooking.objects.filter(site=self.site_one, tank=tank, business_date=selected_date)
        self.assertEqual(bookings.count(), 2)
        self.assertEqual(set(bookings.values_list("shift_label", flat=True)), {"Day", "Night"})
        self.assertEqual(
            {str(quantity) for quantity in bookings.values_list("qty_litres", flat=True)},
            {"100.00", "200.00"},
        )

    def test_book_in_fuel_adds_and_saves_multiple_deliveries_dynamically(self):
        tank = Tank.objects.create(site=self.site_one, name="Tank 1", product="Diesel")
        selected_date = timezone.localdate() - timedelta(days=1)
        url = reverse("blank-site-form", args=[self.site_one.slug, "book-in-fuel"])
        shift_url = f"{url}?date={selected_date.isoformat()}&shift=Day"
        self.client.force_login(self.site_user)

        page = self.client.get(shift_url)
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "Delivery 1")
        self.assertNotContains(page, "Delivery 2")
        self.assertContains(page, "Add another delivery")
        self.assertContains(page, 'name="delivery_count" value="1"')
        self.assertContains(page, "book_in_fuel_deliveries.js")

        response = self.client.post(shift_url, {
            "business_date": selected_date.isoformat(),
            "shift_label": "Day",
            "delivery_count": "2",
            "delivery_1_truck_reference": "Truck A",
            f"delivery_1_tank_{tank.pk}_qty_litres": "100.00",
            "delivery_2_truck_reference": "Truck B",
            f"delivery_2_tank_{tank.pk}_qty_litres": "200.00",
        })

        self.assertEqual(response.status_code, 302)
        bookings = FuelBooking.objects.filter(site=self.site_one, tank=tank, business_date=selected_date, shift_label="Day")
        self.assertEqual(bookings.count(), 2)
        self.assertEqual(
            set(bookings.values_list("delivery_number", "truck_reference", "qty_litres")),
            {(1, "Truck A", 100), (2, "Truck B", 200)},
        )
        reopened = self.client.get(url, {"date": selected_date.isoformat(), "shift": "Day"})
        self.assertContains(reopened, "Delivery 1")
        self.assertContains(reopened, "Delivery 2")
        self.assertContains(reopened, 'value="Truck A"')
        self.assertContains(reopened, 'value="Truck B"')

    def test_book_in_fuel_rejects_more_than_five_deliveries(self):
        tank = Tank.objects.create(site=self.site_one, name="Tank 1", product="Diesel")
        selected_date = timezone.localdate() - timedelta(days=1)
        url = reverse("blank-site-form", args=[self.site_one.slug, "book-in-fuel"])
        self.client.force_login(self.site_user)

        response = self.client.post(f"{url}?date={selected_date.isoformat()}&shift=Day", {
            "business_date": selected_date.isoformat(),
            "shift_label": "Day",
            "delivery_count": "6",
            "delivery_1_truck_reference": "Truck A",
            f"delivery_1_tank_{tank.pk}_qty_litres": "100.00",
        })

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Ensure this value is less than or equal to 5")
        self.assertFalse(FuelBooking.objects.filter(site=self.site_one, business_date=selected_date).exists())

    def test_transfer_fuel_uses_site_tanks_and_saves_date_shift_and_audit(self):
        self.site_one.shift_count = 2
        self.site_one.save(update_fields=["shift_count"])
        source = Tank.objects.create(site=self.site_one, name="Tank 1", product="Diesel")
        destination = Tank.objects.create(site=self.site_one, name="Tank 2", product="Diesel")
        petrol_tank = Tank.objects.create(site=self.site_one, name="Tank 3", product="Petrol")
        other_site_tank = Tank.objects.create(site=self.site_two, name="Other tank", product="Diesel")
        selected_date = timezone.localdate() - timedelta(days=1)
        url = reverse("blank-site-form", args=[self.site_one.slug, "transfer-fuel"])
        self.client.force_login(self.site_user)

        page = self.client.get(url, {"date": selected_date.isoformat(), "shift": "Night"})
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "Return")
        self.assertContains(page, "From tank")
        self.assertContains(page, "To tank")
        self.assertContains(page, "Tank 1 - Diesel")
        self.assertContains(page, "Tank 2 - Diesel")
        self.assertContains(page, "Tank 3 - Petrol")
        self.assertNotContains(page, str(other_site_tank))
        self.assertContains(page, "Amount (L)")
        self.assertContains(page, "Save and Continue")
        self.assertContains(page, "Save and Exit")
        self.assertNotContains(page, "Save this form")
        self.assertContains(page, 'data-workflow-draft-key="transfer-fuel"')
        self.assertContains(page, "data-unsaved-return")
        self.assertGreaterEqual(page.content.decode().count("data-unsaved-return"), 2)

        invalid = self.client.post(f"{url}?date={selected_date.isoformat()}&shift=Night", {
            "business_date": selected_date.isoformat(),
            "shift_label": "Night",
            "from_tank": str(source.pk),
            "to_tank": str(source.pk),
            "amount_litres": "15.00",
        })
        self.assertEqual(invalid.status_code, 200)
        self.assertContains(invalid, "Choose a different destination tank.")
        self.assertEqual(FuelTransfer.objects.count(), 0)
        invalid_product = self.client.post(f"{url}?date={selected_date.isoformat()}&shift=Night", {
            "business_date": selected_date.isoformat(),
            "shift_label": "Night",
            "from_tank": str(source.pk),
            "to_tank": str(petrol_tank.pk),
            "amount_litres": "15.00",
        })
        self.assertEqual(invalid_product.status_code, 200)
        self.assertContains(invalid_product, "same product")
        self.assertEqual(FuelTransfer.objects.count(), 0)

        response = self.client.post(f"{url}?date={selected_date.isoformat()}&shift=Night", {
            "business_date": selected_date.isoformat(),
            "shift_label": "Night",
            "save_mode": "continue",
            "from_tank": str(source.pk),
            "to_tank": str(destination.pk),
            "amount_litres": "125.50",
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], f"{url}?date={selected_date.isoformat()}&shift=Night&workflow_saved=transfer-fuel")
        transfer = FuelTransfer.objects.get(site=self.site_one)
        self.assertEqual(transfer.business_date, selected_date)
        self.assertEqual(transfer.shift_label, "Night")
        self.assertEqual(transfer.from_tank, source)
        self.assertEqual(transfer.to_tank, destination)
        self.assertEqual(str(transfer.amount_litres), "125.50")
        self.assertTrue(self.site_one.audit_events.filter(category="Transfer Fuel").exists())
        exit_response = self.client.post(f"{url}?date={selected_date.isoformat()}&shift=Night", {
            "business_date": selected_date.isoformat(),
            "shift_label": "Night",
            "save_mode": "exit",
            "from_tank": str(source.pk),
            "to_tank": str(destination.pk),
            "amount_litres": "5.00",
        })
        self.assertEqual(exit_response.status_code, 302)
        self.assertEqual(exit_response["Location"], f"{reverse('site-dashboard', args=[self.site_one.slug])}?date={selected_date.isoformat()}&shift=Night&workflow_saved=transfer-fuel")
        self.assertEqual(FuelTransfer.objects.filter(site=self.site_one).count(), 2)
        history = self.client.get(reverse("site-form-history", args=[self.site_one.slug, "transfer-fuel"]), {
            "date": selected_date.isoformat(),
            "shift": "Night",
        })
        self.assertEqual(history.status_code, 200)
        self.assertContains(history, "Tank 1 - Diesel")
        self.assertContains(history, "Tank 2 - Diesel")
        self.assertContains(history, "125.50")

    def test_site_forms_and_user_management_link_to_history(self):
        self.site_user.fuel_profile.can_manage_users = True
        self.site_user.fuel_profile.save(update_fields=["can_manage_users"])
        SiteGroup.objects.create(site=self.site_one, name="Test group", form_permissions=["book-in-fuel"])
        self.client.force_login(self.site_user)
        history_url = reverse("site-history", args=[self.site_one.slug])
        urls = (
            reverse("site-users", args=[self.site_one.slug]),
            reverse("site-groups", args=[self.site_one.slug]),
        )

        for url in urls:
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, history_url)
                if url == reverse("site-groups", args=[self.site_one.slug]):
                    self.assertContains(response, "selectfilter")
                    self.assertContains(response, "Granted forms")

        create_response = self.client.get(reverse("site-user-create", args=[self.site_one.slug]))
        self.assertEqual(create_response.status_code, 302)
        self.assertEqual(create_response["Location"], reverse("site_admin:auth_user_add"))

        cash_up_url = f"{reverse('blank-site-form', args=[self.site_one.slug, 'cash-up'])}?date={timezone.localdate().isoformat()}&shift=Day"
        cash_up_response = self.client.get(cash_up_url)
        self.assertEqual(cash_up_response.status_code, 200)
        self.assertContains(cash_up_response, reverse("site-form-history", args=[self.site_one.slug, "cash-up"]))
        self.assertNotContains(cash_up_response, history_url)

    def test_deleting_site_group_deletes_linked_django_group(self):
        site_group = SiteGroup.objects.create(site=self.site_one, name="Temporary operators")
        django_group_id = site_group.django_group_id

        site_group.delete()

        self.assertFalse(SiteGroup.objects.filter(pk=site_group.pk).exists())
        self.assertFalse(Group.objects.filter(pk=django_group_id).exists())

    def test_site_audit_events_prevent_site_deletion(self):
        site = Site.objects.create(name="Protected audit site")
        SiteAuditEvent.objects.create(
            site=site,
            category="Test",
            object_label="Retained event",
            action="created",
        )

        with self.assertRaises(ProtectedError):
            site.delete()

        self.assertTrue(SiteAuditEvent.objects.filter(site=site).exists())

    def test_database_constraints_reject_invalid_fuel_amounts_and_same_tank_transfer(self):
        tank = Tank.objects.create(site=self.site_one, name="Constraint tank", product="Diesel")
        invalid_writes = (
            lambda: FuelBooking.objects.create(
                site=self.site_one,
                tank=tank,
                business_date=timezone.localdate(),
                shift_label="Day",
                delivery_number=1,
                qty_litres=Decimal("0.00"),
                created_by=self.site_user,
            ),
            lambda: FuelTransfer.objects.create(
                site=self.site_one,
                from_tank=tank,
                to_tank=tank,
                business_date=timezone.localdate(),
                shift_label="Day",
                amount_litres=Decimal("1.00"),
                created_by=self.site_user,
            ),
            lambda: FuelTransfer.objects.create(
                site=self.site_one,
                from_tank=tank,
                to_tank=tank,
                business_date=timezone.localdate(),
                shift_label="Day",
                amount_litres=Decimal("0.00"),
                created_by=self.site_user,
            ),
        )

        for create_invalid_record in invalid_writes:
            with self.subTest(create_invalid_record=create_invalid_record), self.assertRaises(IntegrityError):
                with transaction.atomic():
                    create_invalid_record()

    def test_site_user_and_group_creation_are_recorded_in_history(self):
        self.site_user.fuel_profile.can_manage_users = True
        self.site_user.fuel_profile.save(update_fields=["can_manage_users"])
        self.client.force_login(self.site_user)

        group_response = self.client.post(reverse("site-groups", args=[self.site_one.slug]), {"name": "Shift Leads"})
        self.assertEqual(group_response.status_code, 302)
        group = SiteGroup.objects.get(site=self.site_one, name="Shift Leads")
        create_response = self.client.get(reverse("site-user-create", args=[self.site_one.slug]))
        self.assertEqual(create_response.status_code, 302)
        self.assertEqual(create_response["Location"], reverse("site_admin:auth_user_add"))
        self.assertEqual(self.site_one.audit_events.count(), 1)
        self.assertContains(self.client.get(reverse("site-history", args=[self.site_one.slug])), "Site group")

    def test_site_user_editor_changes_only_users_at_the_current_site(self):
        self.site_user.fuel_profile.can_manage_users = True
        self.site_user.fuel_profile.save(update_fields=["can_manage_users"])
        target = User.objects.create_user(username="site-target", password="initial-password")
        UserProfile.objects.create(user=target, role=UserProfile.Role.SITE, site=self.site_one)
        other_site_user = User.objects.create_user(username="other-site-target", password="initial-password")
        UserProfile.objects.create(user=other_site_user, role=UserProfile.Role.SITE, site=self.site_two)
        self.client.force_login(self.site_user)
        edit_url = reverse("site-user-edit", args=[self.site_one.slug, target.pk])

        response = self.client.get(edit_url)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], reverse("site_admin:auth_user_change", args=[target.pk]))
        self.assertEqual(self.client.get(reverse("site-user-edit", args=[self.site_one.slug, other_site_user.pk])).status_code, 404)

    def test_site_user_can_access_native_user_admin_without_global_auth_perms(self):
        self.site_user.is_staff = True
        self.site_user.save(update_fields=["is_staff"])
        self.site_user.fuel_profile.can_manage_users = True
        self.site_user.fuel_profile.save(update_fields=["can_manage_users"])
        self.client.force_login(self.site_user)

        self.client.get(reverse("site-admin-users", args=[self.site_one.slug]))
        response = self.client.get(reverse("site_admin:auth_user_add"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'name="groups"')
        self.assertContains(response, 'name="user_permissions"')
        self.assertContains(response, "Important dates")
        self.assertNotContains(response, "FuelLedger access")

    def test_site_user_admin_uses_native_forms_with_site_scoped_records(self):
        self.site_user.fuel_profile.can_manage_users = True
        self.site_user.fuel_profile.save(update_fields=["can_manage_users"])
        site_group = SiteGroup.objects.create(site=self.site_one, name="Site one team")
        other_group = SiteGroup.objects.create(site=self.site_two, name="Site two team")
        local_user = User.objects.create_user(username="local-member", password="test-pass-123")
        UserProfile.objects.create(user=local_user, role=UserProfile.Role.SITE, site=self.site_one)
        remote_user = User.objects.create_user(username="remote-member", password="test-pass-123")
        UserProfile.objects.create(user=remote_user, role=UserProfile.Role.SITE, site=self.site_two)
        site_group.users.add(local_user)
        other_group.users.add(remote_user)
        site_group.django_group.user_set.add(local_user)
        other_group.django_group.user_set.add(remote_user)
        self.client.force_login(self.site_user)

        users_entry = self.client.get(reverse("site-admin-users", args=[self.site_one.slug]))
        self.assertEqual(users_entry.status_code, 302)
        self.assertEqual(users_entry["Location"], reverse("site_admin:auth_user_changelist"))
        users_page = self.client.get(users_entry["Location"])
        self.assertEqual(users_page.status_code, 200)
        home_response = self.client.get(reverse("site_admin:index"))
        self.assertRedirects(home_response, reverse("site-dashboard", args=[self.site_one.slug]), fetch_redirect_response=False)
        self.assertContains(users_page, "local-member")
        self.assertNotContains(users_page, "remote-member")
        self.assertEqual(self.client.get(reverse("site-admin-user-edit", args=[self.site_one.slug, remote_user.pk])).status_code, 404)
        native_user_edit = self.client.get(reverse("site_admin:auth_user_change", args=[local_user.pk]))
        self.assertEqual(native_user_edit.status_code, 200)
        self.assertContains(native_user_edit, site_group.django_group.name)
        self.assertNotContains(native_user_edit, other_group.django_group.name)
        add_user_entry = self.client.get(reverse("site-admin-user-add", args=[self.site_one.slug]))
        add_user_page = self.client.get(add_user_entry["Location"])
        self.assertEqual(add_user_page.status_code, 200)
        self.assertContains(add_user_page, 'name="password1"')
        self.assertContains(add_user_page, 'name="password2"')
        self.assertContains(add_user_page, 'name="user_permissions"')
        self.assertNotContains(add_user_page, "FuelLedger access")
        self.assertNotContains(add_user_page, "Superuser status")
        user_data = {
            "username": "django-site-member",
            "password1": "safe-test-password-123",
            "password2": "safe-test-password-123",
        }
        add_user_response = self.client.post(add_user_entry["Location"], user_data)
        self.assertEqual(add_user_response.status_code, 302)
        new_site_user = User.objects.get(username="django-site-member")
        self.assertEqual(new_site_user.fuel_profile.site, self.site_one)
        self.assertEqual(new_site_user.fuel_profile.role, UserProfile.Role.SITE)
        self.assertEqual(new_site_user.fuel_profile.form_permissions, ["book-in-fuel", "tank-reading", "mechanical-readings", "electronic-readings", "cash-up"])

        groups_entry = self.client.get(reverse("site-admin-groups", args=[self.site_one.slug]))
        self.assertEqual(groups_entry.status_code, 302)
        groups_page = self.client.get(groups_entry["Location"])
        self.assertEqual(groups_page.status_code, 200)
        self.assertContains(groups_page, site_group.django_group.name)
        self.assertNotContains(groups_page, other_group.django_group.name)
        add_group_page = self.client.get(reverse("site_admin:auth_group_add"))
        self.assertEqual(add_group_page.status_code, 200)
        self.assertContains(add_group_page, "FuelLedger site access")
        group_formset = add_group_page.context["inline_admin_formsets"][0].formset
        self.assertIn("form_permissions", group_formset.forms[0].fields)
        group_form = group_formset.forms[0]
        group_data = {
            "name": "Site one native group",
            f"{group_formset.prefix}-TOTAL_FORMS": "1",
            f"{group_formset.prefix}-INITIAL_FORMS": "0",
            f"{group_formset.prefix}-MIN_NUM_FORMS": "0",
            f"{group_formset.prefix}-MAX_NUM_FORMS": "1",
            group_form["site"].html_name: str(self.site_one.pk),
            group_form["name"].html_name: "Native operators",
            group_form["form_permissions"].html_name: ["cash-up"],
        }
        add_group_response = self.client.post(reverse("site_admin:auth_group_add"), group_data)
        self.assertEqual(add_group_response.status_code, 302)
        native_site_group = SiteGroup.objects.get(site=self.site_one, name="Native operators")
        self.assertEqual(native_site_group.form_permissions, ["cash-up"])
        self.assertEqual(native_site_group.django_group.name, f"Site {self.site_one.pk} - Native operators")
        self.assertEqual(self.client.get("/site-admin/auth/user/").status_code, 200)

    def test_site_manager_cannot_enter_native_admin_for_another_site(self):
        self.site_user.fuel_profile.can_manage_users = True
        self.site_user.fuel_profile.save(update_fields=["can_manage_users"])
        self.client.force_login(self.site_user)

        response = self.client.get(reverse("site-admin-users", args=[self.site_two.slug]))

        self.assertEqual(response.status_code, 403)

    def test_site_group_grants_are_site_scoped_and_control_form_access(self):
        self.site_user.fuel_profile.can_manage_users = True
        self.site_user.fuel_profile.form_permissions = []
        self.site_user.fuel_profile.save(update_fields=["can_manage_users", "form_permissions"])
        self.client.force_login(self.site_user)

        response = self.client.post(reverse("site-groups", args=[self.site_one.slug]), {
            "name": "Book-in operators",
            "users": [str(self.site_user.pk)],
            "form_permissions": ["book-in-fuel"],
        })

        self.assertEqual(response.status_code, 302)
        group = SiteGroup.objects.get(site=self.site_one, name="Book-in operators")
        self.assertEqual(group.form_permissions, ["book-in-fuel"])
        self.assertIn(self.site_user, group.django_group.user_set.all())
        dashboard = self.client.get(reverse("site-dashboard", args=[self.site_one.slug]), {
            "date": timezone.localdate().isoformat(),
            "shift": "Day",
        })
        self.assertContains(dashboard, "Book IN Fuel")
        self.assertNotContains(dashboard, "Tank Reading")
        self.assertNotContains(dashboard, "Cash Up")
        self.assertEqual(self.client.get(
            f"{reverse('blank-site-form', args=[self.site_one.slug, 'cash-up'])}?date={timezone.localdate().isoformat()}&shift=Day",
        ).status_code, 403)
        self.assertEqual(self.client.get(
            f"{reverse('blank-site-form', args=[self.site_one.slug, 'book-in-fuel'])}?date={timezone.localdate().isoformat()}&shift=Day",
        ).status_code, 200)

    def test_site_group_edit_updates_site_members_and_permissions(self):
        self.site_user.fuel_profile.can_manage_users = True
        self.site_user.fuel_profile.save(update_fields=["can_manage_users"])
        group = SiteGroup.objects.create(site=self.site_one, name="Cash-up team", form_permissions=["cash-up"])
        self.client.force_login(self.site_user)
        edit_url = reverse("site-group-edit", args=[self.site_one.slug, group.pk])
        self.assertEqual(self.client.get(edit_url).status_code, 200)
        self.assertEqual(self.client.get(reverse("site-group-edit", args=[self.site_two.slug, group.pk])).status_code, 403)

        response = self.client.post(edit_url, {
            "name": "Fuel team",
            "users": [str(self.site_user.pk)],
            "form_permissions": ["book-in-fuel", "tank-reading"],
        })

        self.assertEqual(response.status_code, 302)
        group.refresh_from_db()
        self.assertEqual(group.name, "Fuel team")
        self.assertEqual(group.form_permissions, ["book-in-fuel", "tank-reading"])
        self.assertIn(self.site_user, group.users.all())
        self.assertTrue(self.site_one.audit_events.filter(category="Site group", object_label="Fuel team", action="changed").exists())

    def test_form_history_is_limited_to_selected_form_date_and_shift(self):
        self.client.force_login(self.site_user)
        selected_date = timezone.localdate() - timedelta(days=1)
        other_date = selected_date - timedelta(days=1)
        SiteAuditEvent.objects.create(
            site=self.site_one,
            actor=self.site_user,
            category="Book IN Fuel",
            object_label=f"{selected_date.isoformat()} / Day",
            action="saved",
            after={"reference": "TRUCK-A"},
        )
        SiteAuditEvent.objects.create(
            site=self.site_one,
            actor=self.site_user,
            category="Book IN Fuel",
            object_label=f"{other_date.isoformat()} / Day",
            action="saved",
            after={"reference": "TRUCK-OLD"},
        )
        SiteAuditEvent.objects.create(
            site=self.site_one,
            actor=self.site_user,
            category="Daily Fuel Readings",
            object_label=f"{selected_date.isoformat()} / Day",
            action="created",
            after={"dip_litres": "100.00"},
        )

        response = self.client.get(
            reverse("site-form-history", args=[self.site_one.slug, "book-in-fuel"]),
            {"date": selected_date.isoformat(), "shift": "Day"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["events"].count(), 1)
        self.assertContains(response, "TRUCK-A")
        self.assertNotContains(response, "TRUCK-OLD")
        self.assertNotContains(response, "Daily Fuel Readings")
        self.assertContains(response, "Book IN Fuel history")
        self.assertContains(response, "history-table")
        self.assertContains(response, "<th>Action</th>")
        self.assertContains(response, "Reference: TRUCK-A")
        self.assertNotContains(response, "View changes")

    def test_site_history_excludes_hq_configuration_events(self):
        self.client.force_login(self.site_user)
        SiteAuditEvent.objects.create(
            site=self.site_one,
            actor=self.hq_user,
            origin=SiteAuditEvent.Origin.HQ,
            category="Tank",
            object_label="HQ tank configuration",
            action="changed",
        )
        SiteAuditEvent.objects.create(
            site=self.site_one,
            actor=self.site_user,
            category="Book IN Fuel",
            object_label="site delivery entry",
            action="saved",
        )

        response = self.client.get(reverse("site-history", args=[self.site_one.slug]))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["events"].count(), 1)
        self.assertContains(response, "site delivery entry")
        self.assertNotContains(response, "HQ tank configuration")


class DailyFuelReadingWorkflowTests(TestCase):
    def setUp(self):
        self.media_root = tempfile.TemporaryDirectory()
        self.addCleanup(self.media_root.cleanup)
        media_override = override_settings(MEDIA_ROOT=self.media_root.name)
        media_override.enable()
        self.addCleanup(media_override.disable)
        self.site = Site.objects.create(name="Reading Site", shift_count=2)
        self.tank = Tank.objects.create(site=self.site, name="Tank 1", product="Diesel")
        self.tank_two = Tank.objects.create(site=self.site, name="Tank 2", product="Petrol")
        self.nozzle = Nozzle.objects.create(tank=self.tank, name="Nozzle 1")
        self.nozzle_two = Nozzle.objects.create(tank=self.tank_two, name="Nozzle 2")
        self.user = User.objects.create_user(username="reader", password="test-pass-123")
        UserProfile.objects.create(user=self.user, role=UserProfile.Role.SITE, site=self.site)
        self.client = Client()
        self.client.force_login(self.user)
        self.business_date = timezone.localdate() - timedelta(days=1)

    def test_tank_dip_cannot_exceed_configured_capacity(self):
        self.tank.capacity_litres = Decimal("1000.00")
        self.tank.save(update_fields=["capacity_litres"])
        reading = DailyFuelReading.objects.create(
            site=self.site,
            business_date=self.business_date,
            shift_label="Night",
            created_by=self.user,
            updated_by=self.user,
        )
        dip = TankDipReading(
            daily_reading=reading,
            tank=self.tank,
            dip_litres=Decimal("1000.01"),
        )

        with self.assertRaises(ValidationError):
            dip.full_clean()

    def test_report_import_requires_confirmation_then_saves_mapped_electronic_readings(self):
        report = {
            "period_from": datetime(2026, 10, 6, 0, 0),
            "period_to": datetime(2026, 10, 6, 23, 59, 59),
            "business_date": date(2026, 10, 6),
            "site_name": "Reading Site",
            "warnings": ["Pump fuel sales do not match the POS fuel sales total."],
            "cash_up": {
                "forecourt_total": Decimal("119973.10"),
                "safedrops": Decimal("25130.00"),
                "account_1": Decimal("2162.20"),
                "payout_1": Decimal("2142.45"),
                "shop_total": Decimal("11652.34"),
                "cash_float": Decimal("2292.39"),
                "credit_card_total": Decimal("18250.35"),
                "fleet_card_total": Decimal("20.00"),
                "debit_card_total": Decimal("30.00"),
                "voucher_1": Decimal("60.50"),
            },
            "fuel_sales": [
                {"grade": "Diesel", "litres": Decimal("2166.44")},
                {"grade": "Petrol", "litres": Decimal("837.79")},
            ],
            "tank_readings": [
                {"row": 1, "grade": "Diesel", "grade_index": 1, "opening": Decimal("800.00"), "closing": Decimal("900.00")},
                {"row": 2, "grade": "Petrol", "grade_index": 1, "opening": Decimal("100.00"), "closing": Decimal("200.00")},
            ],
            "nozzles": [
                {
                    "number": 1,
                    "grade": "DIESEL50PPM",
                    "opening": Decimal("7040.00"),
                    "closing": Decimal("7667.00"),
                    "totalizer_litres": Decimal("627.00"),
                    "sales_litres": Decimal("626.58"),
                    "variance": Decimal("-0.42"),
                },
                {
                    "number": 2,
                    "grade": "ULP95",
                    "opening": Decimal("727245.00"),
                    "closing": Decimal("727464.00"),
                    "totalizer_litres": Decimal("219.00"),
                    "sales_litres": Decimal("218.95"),
                    "variance": Decimal("-0.05"),
                },
            ],
            "mechanical_nozzles": [{
                "number": 1,
                "grade": "DIESEL50PPM",
                "opening": Decimal("8000.00"),
                "closing": Decimal("8600.00"),
                "totalizer_litres": Decimal("600.00"),
                "sales_litres": Decimal("600.00"),
                "variance": Decimal("0.00"),
            }],
        }
        upload_url = f"{reverse('fuel-report-import', args=[self.site.slug])}?date=2026-10-06&shift=Night"
        upload = SimpleUploadedFile("report.pdf", b"%PDF-report", content_type="application/pdf")

        with patch("ledger.views.parse_pdf", return_value=report):
            preview = self.client.post(upload_url, {"action": "upload", "shift_label": "Night", "report_pdf": upload})

        self.assertEqual(preview.status_code, 200)
        self.assertContains(preview, "Review report values")
        self.assertContains(preview, "This report imports readings")
        self.assertNotContains(preview, "Report checks need review")
        self.assertNotContains(preview, 'name="nozzle_1"')
        self.assertNotContains(preview, 'name="product_diesel"')
        self.assertContains(preview, "Nozzle 1 / Tank 1 / Diesel")
        self.assertContains(preview, "Diesel</td>")
        self.assertContains(preview, "18250.35")
        self.assertContains(preview, "Total Fleet Card")
        self.assertContains(preview, "Total Debit Card")
        self.assertContains(preview, "Mechanical Readings")
        self.assertEqual(preview.context["report"]["nozzles"][0]["review_opening"], "7040.00")
        self.assertFalse(preview.context["overwrite_existing"])
        self.assertFalse(DailyFuelReading.objects.exists())
        token = preview.context["report_token"]
        confirmed = self.client.post(upload_url, {
            "action": "confirm",
            "selected_date": "2026-10-06",
            "report_token": token,
            "shift_label": "Night",
            "tank_diesel_1": str(self.tank.pk),
            "tank_opening_diesel_1": "800.00",
            "tank_closing_diesel_1": "900.00",
            "tank_petrol_1": str(self.tank_two.pk),
            "tank_opening_petrol_1": "100.00",
            "tank_closing_petrol_1": "200.00",
            "cash_up_forecourt_total": "119973.10",
            "cash_up_shop_total": "11652.34",
            "cash_up_safedrops": "25130.00",
            "cash_up_cash_float": "2292.39",
            "cash_up_account_1": "2162.20",
            "cash_up_payout_1": "2142.45",
            "cash_up_voucher_1": "60.50",
            "cash_up_fleet_card_total": "20.00",
            "cash_up_debit_card_total": "30.00",
            "remember_mappings": "on",
        })

        self.assertEqual(confirmed.status_code, 302)
        reading = DailyFuelReading.objects.get(site=self.site, business_date=date(2026, 10, 6), shift_label="Night")
        first = reading.nozzle_readings.get(nozzle=self.nozzle)
        self.assertEqual(first.electronic_opening_reading, Decimal("7040.00"))
        self.assertEqual(first.electronic_reading, Decimal("7667.00"))
        self.assertEqual(first.mechanical_opening_reading, Decimal("8000.00"))
        self.assertEqual(first.mechanical_reading, Decimal("8600.00"))
        second = reading.nozzle_readings.get(nozzle=self.nozzle_two)
        self.assertEqual(second.electronic_opening_reading, Decimal("727245.00"))
        self.assertEqual(second.electronic_reading, Decimal("727464.00"))
        self.assertEqual(reading.fuel_sales, {"Diesel": "2166.44", "Petrol": "837.79"})
        diesel_dip = reading.tank_readings.get(tank=self.tank)
        self.assertEqual(diesel_dip.opening_dip_litres, Decimal("800.00"))
        self.assertEqual(diesel_dip.dip_litres, Decimal("900.00"))
        petrol_dip = reading.tank_readings.get(tank=self.tank_two)
        self.assertEqual(petrol_dip.opening_dip_litres, Decimal("100.00"))
        self.assertEqual(petrol_dip.dip_litres, Decimal("200.00"))
        cash_up = CashUpShiftRecord.objects.get(site=self.site, business_date=date(2026, 10, 6), shift_label="Night")
        self.assertEqual(cash_up.values["forecourt_total"], "119973.10")
        self.assertEqual(cash_up.values["safedrops"], "25130.00")
        self.assertEqual(cash_up.values["sales_account_1"], "2162.20")
        self.assertEqual(cash_up.values["payout_1"], "2142.45")
        self.assertEqual(cash_up.values["shop_total"], "11652.34")
        self.assertEqual(cash_up.values["cash_float"], "2292.39")
        self.assertEqual(cash_up.values["voucher_1"], "60.50")
        self.assertEqual(cash_up.values["pos_total_credit_card"], "18250.35")
        self.assertEqual(cash_up.values["fleet_card_total"], "20.00")
        self.assertEqual(cash_up.values["debit_card_total"], "30.00")
        self.assertEqual(cash_up.values["totals"]["fuel"], "131625.44")
        self.assertEqual(cash_up.values["totals"]["cash"], "27422.39")
        self.assertEqual(cash_up.values["totals"]["vouchers"], "60.50")
        self.assertEqual(cash_up.values["totals"]["manual_shop"], "50.00")
        card_machines = self.client.get(
            reverse("cash-up-entry", args=[self.site.slug, "manual-shop"]),
            {"date": "2026-10-06", "shift": "Night"},
        )
        self.assertContains(card_machines, 'data-pos-card-total="18300.35">18300.35')
        attachment = POSReportAttachment.objects.get(site=self.site, business_date=date(2026, 10, 6))
        self.assertTrue(attachment.pdf)
        self.assertIsNotNone(attachment.imported_at)
        self.site.refresh_from_db()
        self.assertEqual(self.site.report_nozzle_mapping, {"1": self.nozzle.pk, "2": self.nozzle_two.pk})
        self.assertEqual(self.site.report_product_mapping, {"diesel": "Diesel", "petrol": "Petrol"})
        self.assertEqual(self.site.report_tank_mapping, {"diesel_1": self.tank.pk, "petrol_1": self.tank_two.pk})

        self.nozzle.name = "Dispenser Alpha"
        self.nozzle.save(update_fields=["name"])
        upload = SimpleUploadedFile("report.pdf", b"%PDF-report", content_type="application/pdf")
        with patch("ledger.views.parse_pdf", return_value=report):
            next_preview = self.client.post(upload_url, {"action": "upload", "shift_label": "Night", "report_pdf": upload})
        imported_rows = next_preview.context["report"]["nozzles"]
        self.assertEqual(imported_rows[0]["selected_nozzle_id"], self.nozzle.pk)
        self.assertTrue(next_preview.context["overwrite_existing"])

    def test_pos_import_excludes_disabled_tank_and_nozzles_until_enabled(self):
        inactive_tank = Tank.objects.create(
            site=self.site,
            name="Tank 3",
            product="Diesel",
            import_to_pos=False,
        )
        inactive_nozzle = Nozzle.objects.create(tank=inactive_tank, name="Nozzle 13")
        report = {
            "period_from": datetime(2026, 10, 6, 0, 0),
            "period_to": datetime(2026, 10, 6, 23, 59, 59),
            "business_date": date(2026, 10, 6),
            "site_name": "Reading Site",
            "warnings": [],
            "cash_up": {
                "forecourt_total": Decimal("100.00"),
                "safedrops": Decimal("20.00"),
                "account_1": Decimal("3.00"),
                "payout_1": Decimal("4.00"),
            },
            "fuel_sales": [{"grade": "Diesel", "litres": Decimal("10.00")}],
            "tank_readings": [
                {"row": 1, "grade": "Diesel", "grade_index": 1, "opening": Decimal("80.00"), "closing": Decimal("90.00")},
                {"row": 2, "grade": "Diesel", "grade_index": 2, "opening": Decimal("60.00"), "closing": Decimal("70.00")},
            ],
            "nozzles": [
                {"number": 1, "grade": "Diesel", "opening": Decimal("10.00"), "closing": Decimal("20.00"), "totalizer_litres": Decimal("10.00"), "sales_litres": Decimal("10.00"), "variance": Decimal("0.00")},
                {"number": 13, "grade": "Diesel", "opening": Decimal("30.00"), "closing": Decimal("40.00"), "totalizer_litres": Decimal("10.00"), "sales_litres": Decimal("10.00"), "variance": Decimal("0.00")},
            ],
        }
        import_url = f"{reverse('fuel-report-import', args=[self.site.slug])}?date=2026-10-06&shift=Night"
        upload = SimpleUploadedFile("report.pdf", b"%PDF-report", content_type="application/pdf")

        with patch("ledger.views.parse_pdf", return_value=report):
            preview = self.client.post(import_url, {"action": "upload", "shift_label": "Night", "report_pdf": upload})

        self.assertEqual(preview.status_code, 200)
        self.assertEqual([row["number"] for row in preview.context["report"]["nozzles"]], [1])
        self.assertEqual([row["grade_index"] for row in preview.context["report"]["tank_readings"]], [1])
        self.assertContains(preview, "Nozzle 13")
        self.assertContains(preview, "Tank row 2")
        self.assertNotContains(preview, "Tank 3 / Diesel</option>")
        confirmed = self.client.post(import_url, {
            "action": "confirm",
            "selected_date": "2026-10-06",
            "report_token": preview.context["report_token"],
            "shift_label": "Night",
            "tank_diesel_1": str(self.tank.pk),
            "tank_opening_diesel_1": "80.00",
            "tank_closing_diesel_1": "90.00",
            "cash_up_forecourt_total": "100.00",
            "cash_up_safedrops": "20.00",
            "cash_up_account_1": "3.00",
            "cash_up_payout_1": "4.00",
        })
        self.assertEqual(confirmed.status_code, 302)
        reading = DailyFuelReading.objects.get(site=self.site, business_date=date(2026, 10, 6), shift_label="Night")
        self.assertFalse(reading.tank_readings.filter(tank=inactive_tank).exists())
        self.assertFalse(reading.nozzle_readings.filter(nozzle=inactive_nozzle).exists())

        inactive_tank.import_to_pos = True
        inactive_tank.save(update_fields=["import_to_pos"])
        later_report = {
            **report,
            "business_date": date(2026, 10, 7),
            "period_from": datetime(2026, 10, 7, 0, 0),
            "period_to": datetime(2026, 10, 7, 23, 59, 59),
        }
        later_url = f"{reverse('fuel-report-import', args=[self.site.slug])}?date=2026-10-07&shift=Night"
        upload = SimpleUploadedFile("report.pdf", b"%PDF-report", content_type="application/pdf")
        with patch("ledger.views.parse_pdf", return_value=later_report):
            later_preview = self.client.post(later_url, {"action": "upload", "shift_label": "Night", "report_pdf": upload})
        self.assertEqual([row["number"] for row in later_preview.context["report"]["nozzles"]], [1, 13])
        self.assertEqual([row["grade_index"] for row in later_preview.context["report"]["tank_readings"]], [1, 2])
        later_confirmed = self.client.post(later_url, {
            "action": "confirm",
            "selected_date": "2026-10-07",
            "report_token": later_preview.context["report_token"],
            "shift_label": "Night",
            "tank_diesel_1": str(self.tank.pk),
            "tank_opening_diesel_1": "80.00",
            "tank_closing_diesel_1": "90.00",
            "tank_diesel_2": str(inactive_tank.pk),
            "tank_opening_diesel_2": "60.00",
            "tank_closing_diesel_2": "70.00",
            "cash_up_forecourt_total": "100.00",
            "cash_up_safedrops": "20.00",
            "cash_up_account_1": "3.00",
            "cash_up_payout_1": "4.00",
        })
        self.assertEqual(later_confirmed.status_code, 302)
        later_reading = DailyFuelReading.objects.get(site=self.site, business_date=date(2026, 10, 7), shift_label="Night")
        self.assertTrue(later_reading.tank_readings.filter(tank=inactive_tank).exists())
        self.assertTrue(later_reading.nozzle_readings.filter(nozzle=inactive_nozzle).exists())

        self.site.use_tank_readings = False
        self.site.save(update_fields=["use_tank_readings"])
        site_disabled_report = {
            **report,
            "business_date": date(2026, 10, 8),
            "period_from": datetime(2026, 10, 8, 0, 0),
            "period_to": datetime(2026, 10, 8, 23, 59, 59),
        }
        site_disabled_url = f"{reverse('fuel-report-import', args=[self.site.slug])}?date=2026-10-08&shift=Night"
        upload = SimpleUploadedFile("report.pdf", b"%PDF-report", content_type="application/pdf")
        with patch("ledger.views.parse_pdf", return_value=site_disabled_report):
            site_disabled_preview = self.client.post(
                site_disabled_url,
                {"action": "upload", "shift_label": "Night", "report_pdf": upload},
            )
        self.assertEqual(site_disabled_preview.status_code, 200)
        self.assertFalse(site_disabled_preview.context["report"]["tank_readings"])
        self.assertContains(site_disabled_preview, "Tank Reading disabled for site")
        site_disabled_confirmed = self.client.post(site_disabled_url, {
            "action": "confirm",
            "selected_date": "2026-10-08",
            "report_token": site_disabled_preview.context["report_token"],
            "shift_label": "Night",
            "cash_up_forecourt_total": "100.00",
            "cash_up_safedrops": "20.00",
            "cash_up_account_1": "3.00",
            "cash_up_payout_1": "4.00",
        })
        self.assertEqual(site_disabled_confirmed.status_code, 302)
        site_disabled_reading = DailyFuelReading.objects.get(
            site=self.site,
            business_date=date(2026, 10, 8),
            shift_label="Night",
        )
        self.assertFalse(site_disabled_reading.tank_readings.exists())

    def test_confirmed_opening_mismatch_notifies_hq_until_cleared(self):
        CashUpShiftRecord.objects.create(
            site=self.site,
            business_date=date(2026, 10, 5),
            shift_label="Day",
            created_by=self.user,
            values={"pos_shift_number": "1727"},
        )
        previous = DailyFuelReading.objects.create(
            site=self.site,
            business_date=date(2026, 10, 5),
            shift_label="Day",
            created_by=self.user,
            updated_by=self.user,
        )
        NozzleFuelReading.objects.create(
            daily_reading=previous,
            nozzle=self.nozzle,
            electronic_opening_reading=Decimal("6900.00"),
            electronic_reading=Decimal("7000.00"),
        )
        report = {
            "period_from": datetime(2026, 10, 6, 0, 0),
            "period_to": datetime(2026, 10, 6, 23, 59, 59),
            "business_date": date(2026, 10, 6),
            "site_name": "Reading Site",
            "pos_shift_number": "1729",
            "warnings": [],
            "cash_up": {
                "forecourt_total": Decimal("100.00"),
                "safedrops": Decimal("20.00"),
                "account_1": Decimal("3.00"),
                "payout_1": Decimal("4.00"),
            },
            "fuel_sales": [{"grade": "Diesel", "litres": Decimal("10.00")}],
            "tank_readings": [
                {"row": 1, "grade": "Diesel", "grade_index": 1, "opening": Decimal("80.00"), "closing": Decimal("90.00")},
            ],
            "nozzles": [{
                "number": 1,
                "grade": "DIESEL50PPM",
                "opening": Decimal("7040.00"),
                "closing": Decimal("7667.00"),
                "totalizer_litres": Decimal("627.00"),
                "sales_litres": Decimal("626.58"),
                "variance": Decimal("-0.42"),
            }],
        }
        upload_url = f"{reverse('fuel-report-import', args=[self.site.slug])}?date=2026-10-06&shift=Night"
        upload = SimpleUploadedFile("report.pdf", b"%PDF-report", content_type="application/pdf")
        with patch("ledger.views.parse_pdf", return_value=report):
            preview = self.client.post(upload_url, {"action": "upload", "shift_label": "Night", "report_pdf": upload})

        self.assertEqual(preview.status_code, 200)
        self.assertContains(preview, "Previous shift (Opening)")
        self.assertContains(preview, "7000.00")
        self.assertNotContains(preview, "Opening readings differ from the previous shift")
        self.assertContains(preview, "POS shift number is out of sequence")
        self.assertEqual(preview.context["pos_sequence_issue"]["expected_number"], "1728")
        token = preview.context["report_token"]
        payload = {
            "action": "confirm",
            "selected_date": "2026-10-06",
            "report_token": token,
            "shift_label": "Night",
            "nozzle_1": str(self.nozzle.pk),
            "product_diesel": "Diesel",
            "tank_diesel_1": str(self.tank.pk),
            "tank_opening_diesel_1": "80.00",
            "tank_closing_diesel_1": "90.00",
            "cash_up_forecourt_total": "100.00",
            "cash_up_safedrops": "20.00",
            "cash_up_account_1": "3.00",
            "cash_up_payout_1": "4.00",
        }
        confirmed = self.client.post(
            upload_url,
            {**payload, "pos_sequence_confirmed": "1"},
        )
        self.assertEqual(confirmed.status_code, 302)
        alert = FuelReadingSequenceAlert.objects.get(site=self.site)
        self.assertEqual(alert.previous_reading, Decimal("7000.00"))
        self.assertEqual(alert.entered_opening, Decimal("7040.00"))
        self.assertFalse(alert.approved)
        pos_alert = POSShiftSequenceAlert.objects.get(site=self.site)
        self.assertEqual(pos_alert.expected_number, "1728")
        self.assertEqual(pos_alert.entered_number, "1729")
        self.assertFalse(pos_alert.approved)
        imported_cash_up = CashUpShiftRecord.objects.get(site=self.site, business_date=date(2026, 10, 6))
        self.assertEqual(imported_cash_up.values["pos_shift_number"], "1729")
        imported_reading = DailyFuelReading.objects.get(site=self.site, business_date=date(2026, 10, 6))
        self.assertEqual(
            imported_reading.nozzle_readings.get(nozzle=self.nozzle).electronic_opening_reading,
            Decimal("7000.00"),
        )

        hq_user = User.objects.create_user(username="fuel-alert-hq", password="test-pass-123")
        UserProfile.objects.create(user=hq_user, role=UserProfile.Role.HQ)
        self.client.force_login(hq_user)
        dashboard = self.client.get(reverse("hq-dashboard"))
        self.assertContains(dashboard, "Electronic reading opening mismatch")
        self.assertContains(dashboard, "POS shift number alert")
        self.assertEqual(dashboard.context["notification_count"], 2)
        approved = self.client.post(reverse("approve-fuel-reading-alert", args=[alert.pk]))
        self.assertRedirects(approved, reverse("hq-dashboard"), fetch_redirect_response=False)
        alert.refresh_from_db()
        self.assertTrue(alert.approved)
        approved_pos = self.client.post(reverse("approve-pos-shift-alert", args=[pos_alert.pk]))
        self.assertRedirects(approved_pos, reverse("hq-dashboard"), fetch_redirect_response=False)
        pos_alert.refresh_from_db()
        self.assertTrue(pos_alert.approved)

    def test_report_import_rejects_duplicate_automatic_nozzle_mapping(self):
        self.site.report_nozzle_mapping = {
            "1": self.nozzle.pk,
            "2": self.nozzle.pk,
        }
        self.site.save(update_fields=["report_nozzle_mapping"])
        report = {
            "period_from": datetime(2026, 10, 6, 0, 0),
            "period_to": datetime(2026, 10, 6, 23, 59, 59),
            "business_date": date(2026, 10, 6),
            "site_name": "Reading Site",
            "cash_up": {
                "forecourt_total": Decimal("1.00"),
                "safedrops": Decimal("0.00"),
                "account_1": Decimal("0.00"),
                "payout_1": Decimal("0.00"),
            },
            "fuel_sales": [{"grade": "Petrol", "litres": Decimal("2.00")}],
            "tank_readings": [
                {"row": 1, "grade": "Petrol", "grade_index": 1, "opening": Decimal("1.00"), "closing": Decimal("2.00")},
            ],
            "nozzles": [
                {"number": number, "grade": "ULP93", "opening": Decimal("1.00"), "closing": Decimal("2.00"), "totalizer_litres": Decimal("1.00"), "sales_litres": Decimal("1.00"), "variance": Decimal("0.00")}
                for number in (1, 2)
            ],
        }
        upload_url = f"{reverse('fuel-report-import', args=[self.site.slug])}?date=2026-10-06&shift=Night"
        upload = SimpleUploadedFile("report.pdf", b"%PDF-report", content_type="application/pdf")
        with patch("ledger.views.parse_pdf", return_value=report):
            preview = self.client.post(upload_url, {"action": "upload", "shift_label": "Night", "report_pdf": upload})

        rejected = self.client.post(upload_url, {
            "action": "confirm",
            "report_token": preview.context["report_token"],
            "shift_label": "Night",
        })

        self.assertEqual(rejected.status_code, 200)
        self.assertContains(rejected, "precise configured match")
        self.assertFalse(DailyFuelReading.objects.exists())

    def test_report_import_validates_site_and_allows_the_test_site_exception(self):
        report = {
            "period_from": datetime(2026, 10, 6, 0, 0),
            "period_to": datetime(2026, 10, 6, 23, 59, 59),
            "business_date": date(2026, 10, 6),
            "site_name": "Different Site",
            "warnings": [],
            "cash_up": {
                "forecourt_total": Decimal("100.00"),
                "safedrops": Decimal("20.00"),
                "account_1": Decimal("3.00"),
                "payout_1": Decimal("4.00"),
            },
            "fuel_sales": [{"grade": "Diesel", "litres": Decimal("10.00")}],
            "tank_readings": [],
            "nozzles": [{
                "number": 1,
                "grade": "DIESEL50PPM",
                "opening": Decimal("1.00"),
                "closing": Decimal("2.00"),
                "totalizer_litres": Decimal("1.00"),
                "sales_litres": Decimal("1.00"),
                "variance": Decimal("0.00"),
            }],
            "mechanical_nozzles": [],
        }
        upload_url = f"{reverse('fuel-report-import', args=[self.site.slug])}?date=2026-10-06&shift=Night"
        upload = SimpleUploadedFile("report.pdf", b"%PDF-report", content_type="application/pdf")
        with patch("ledger.views.parse_pdf", return_value=report):
            rejected = self.client.post(upload_url, {"action": "upload", "shift_label": "Night", "report_pdf": upload})

        self.assertEqual(rejected.status_code, 200)
        self.assertContains(rejected, "belongs to a different site")
        self.assertFalse(POSReportAttachment.objects.exists())

        trading_site = Site.objects.create(name="Texan Roodeplaat", shift_count=2)
        UserProfile.objects.filter(user=self.user).update(site=trading_site)
        report["site_name"] = "Erius Olie BK t/a Texan Roodeplaat"
        upload = SimpleUploadedFile("report.pdf", b"%PDF-report", content_type="application/pdf")
        with patch("ledger.views.parse_pdf", return_value=report):
            trading_site_accepted = self.client.post(
                f"{reverse('fuel-report-import', args=[trading_site.slug])}?date=2026-10-06&shift=Night",
                {"action": "upload", "shift_label": "Night", "report_pdf": upload},
            )

        self.assertEqual(trading_site_accepted.status_code, 200)
        self.assertEqual(trading_site_accepted.context["mode"], "review")
        self.assertEqual(POSReportAttachment.objects.filter(site=trading_site).count(), 1)

        test_site = Site.objects.create(
            name="Test",
            shift_count=2,
            use_tank_readings=False,
        )
        UserProfile.objects.filter(user=self.user).update(
            site=test_site,
            form_permissions=["electronic-readings", "cash-up"],
        )
        report["site_name"] = "Different Site"
        upload = SimpleUploadedFile("report.pdf", b"%PDF-report", content_type="application/pdf")
        with patch("ledger.views.parse_pdf", return_value=report):
            test_site_accepted = self.client.post(
                f"{reverse('fuel-report-import', args=[test_site.slug])}?date=2026-10-06&shift=Night",
                {"action": "upload", "shift_label": "Night", "report_pdf": upload},
            )

        self.assertEqual(test_site_accepted.status_code, 200)
        self.assertEqual(test_site_accepted.context["mode"], "review")
        self.assertEqual(POSReportAttachment.objects.filter(site=test_site).count(), 1)

    def test_reading_form_has_four_tabs_with_the_current_form_selected(self):
        response = self.client.get(
            reverse("fuel-reading-entry", args=[self.site.slug, "tank-reading"]),
            {"date": self.business_date.isoformat(), "shift": "Night"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Fuel Readings")
        self.assertContains(response, 'aria-selected="true"')
        self.assertContains(response, "Return")
        self.assertContains(response, "History")
        self.assertContains(response, "Save and Continue")
        self.assertContains(response, "Save and Exit")
        self.assertContains(response, 'data-workflow-draft-key="tank-reading"')
        self.assertContains(response, "data-unsaved-return")
        self.assertGreaterEqual(response.content.decode().count("data-unsaved-return"), 6)
        self.assertLess(response.content.decode().index("fuel-workflow-actions"), response.content.decode().index("fuel-reading-tabs"))
        page_html = response.content.decode()
        tab_html = page_html[page_html.index('class="fuel-reading-tabs"'):]
        self.assertLess(tab_html.index("Fuel Sales"), tab_html.index("Tank Reading"))
        self.assertContains(response, "fuel-reading-tab--fuel-sales")
        for reading_type in ("tank-reading", "fuel-sales", "mechanical-readings", "electronic-readings"):
            self.assertContains(response, reverse("fuel-reading-entry", args=[self.site.slug, reading_type]))

    def test_saving_fuel_readings_can_continue_to_the_selected_tab(self):
        url = reverse("fuel-reading-entry", args=[self.site.slug, "fuel-sales"])
        page = self.client.get(url, {"date": self.business_date.isoformat(), "shift": "Night"})
        form = page.context["form"]
        payload = {
            "business_date": self.business_date.isoformat(),
            "shift_label": "Night",
            "save_mode": "continue",
            "next_form": "mechanical-readings",
        }
        payload.update({field_name: "0.00" for _, field_name in form.product_fields})

        response = self.client.post(url, payload)

        self.assertRedirects(
            response,
            f"{reverse('fuel-reading-entry', args=[self.site.slug, 'mechanical-readings'])}"
            f"?date={self.business_date.isoformat()}&shift=Night&workflow_saved=fuel-sales",
            fetch_redirect_response=False,
        )

    def test_site_reading_selection_filters_tabs_entry_and_fuel_report(self):
        self.site.use_tank_readings = False
        self.site.use_mechanical_readings = False
        self.site.use_electronic_readings = False
        self.site.save(update_fields=["use_tank_readings", "use_mechanical_readings", "use_electronic_readings"])
        reading = DailyFuelReading.objects.create(
            site=self.site,
            business_date=self.business_date,
            shift_label="Night",
            created_by=self.user,
            updated_by=self.user,
            fuel_sales={"Diesel": "42.50"},
        )
        TankDipReading.objects.create(daily_reading=reading, tank=self.tank, dip_litres="1000.00")
        NozzleFuelReading.objects.create(
            daily_reading=reading,
            nozzle=self.nozzle,
            mechanical_reading="1200.00",
            electronic_reading="1150.00",
        )

        dashboard = self.client.get(reverse("site-dashboard", args=[self.site.slug]), {
            "date": self.business_date.isoformat(),
            "shift": "Night",
        })
        self.assertContains(dashboard, reverse("fuel-reading-entry", args=[self.site.slug, "fuel-sales"]))
        for reading_type in ("tank-reading", "mechanical-readings", "electronic-readings"):
            self.assertNotContains(dashboard, reverse("fuel-reading-entry", args=[self.site.slug, reading_type]))
            self.assertEqual(
                self.client.get(reverse("fuel-reading-entry", args=[self.site.slug, reading_type]), {
                    "date": self.business_date.isoformat(),
                    "shift": "Night",
                }).status_code,
                404,
            )

        report = self.client.get(reverse("fuel-reports", args=[self.site.slug]), {
            "period": "day",
            "from_date": self.business_date.isoformat(),
        })
        self.assertEqual(report.status_code, 200)
        self.assertEqual(len(report.context["product_rows"]), 1)
        row = report.context["product_rows"][0]
        self.assertEqual(row["fuel_sales"], Decimal("42.50"))
        self.assertIsNone(row["tank_decrease"])
        self.assertIsNone(row["mechanical"])
        self.assertIsNone(row["electronic"])
        self.assertNotContains(report, "Tank decrease")
        self.assertNotContains(report, "Mechanical - Sales")

        self.site.use_fuel_sales = False
        self.site.save(update_fields=["use_fuel_sales"])
        empty_dashboard = self.client.get(reverse("site-dashboard", args=[self.site.slug]), {
            "date": self.business_date.isoformat(),
            "shift": "Night",
        })
        self.assertNotContains(empty_dashboard, "Fuel Readings")
        self.assertEqual(
            self.client.get(reverse("fuel-reports", args=[self.site.slug]), {
                "period": "day",
                "from_date": self.business_date.isoformat(),
            }).status_code,
            403,
        )

    def test_tank_balance_carries_forward_until_a_newer_reading_is_saved(self):
        report_date = timezone.localdate()
        previous_date = report_date - timedelta(days=1)
        previous = DailyFuelReading.objects.create(
            site=self.site,
            business_date=previous_date,
            shift_label="Night",
            created_by=self.user,
            updated_by=self.user,
        )
        TankDipReading.objects.create(daily_reading=previous, tank=self.tank, dip_litres="8500.00")

        report_url = reverse("fuel-reports", args=[self.site.slug])
        report = self.client.get(report_url, {"period": "day", "from_date": report_date.isoformat()})
        balance_row = next(row for row in report.context["tank_balances"] if row["tank"] == self.tank)
        self.assertEqual(balance_row["balance"], Decimal("8500.00"))
        self.assertEqual(balance_row["business_date"], previous_date)

        current = DailyFuelReading.objects.create(
            site=self.site,
            business_date=report_date,
            shift_label="Day",
            created_by=self.user,
            updated_by=self.user,
        )
        TankDipReading.objects.create(daily_reading=current, tank=self.tank, dip_litres="8200.00")
        updated_report = self.client.get(report_url, {"period": "day", "from_date": report_date.isoformat()})
        updated_balance = next(row for row in updated_report.context["tank_balances"] if row["tank"] == self.tank)
        self.assertEqual(updated_balance["balance"], Decimal("8200.00"))
        self.assertEqual(updated_balance["business_date"], report_date)

    def test_configured_shifts_drive_entry_and_reading_history(self):
        self.tank.capacity_litres = "25000.00"
        self.tank.save(update_fields=["capacity_litres"])
        entry_query = {"date": self.business_date.isoformat(), "shift": "Night"}
        dashboard = self.client.get(reverse("site-dashboard", args=[self.site.slug]), entry_query)
        self.assertEqual(dashboard.status_code, 200)
        for reading_type in ("tank-reading", "fuel-sales", "mechanical-readings", "electronic-readings"):
            self.assertContains(dashboard, reverse("fuel-reading-entry", args=[self.site.slug, reading_type]))
        fuel_reports_path = reverse("fuel-reports", args=[self.site.slug])
        self.assertContains(dashboard, fuel_reports_path)
        self.assertEqual(dashboard.content.decode().count(fuel_reports_path), 1)
        self.assertEqual(
            self.client.get(reverse("fuel-reading-entry", args=[self.site.slug, "tank-reading"]), {
                "date": self.business_date.isoformat(),
                "shift": "Morning",
            }).status_code,
            302,
        )

        tank_url = reverse("fuel-reading-entry", args=[self.site.slug, "tank-reading"])
        tank_post_url = f"{tank_url}?date={self.business_date.isoformat()}&shift=Night"
        tank_page = self.client.get(tank_url, entry_query)
        self.assertContains(tank_page, self.tank.name)
        self.assertContains(tank_page, self.tank_two.name)
        self.assertContains(tank_page, "Tank capacity (L)")
        self.assertContains(tank_page, 'value="25000.00" disabled')
        self.assertContains(tank_page, "Depth (cm)")
        self.assertNotContains(tank_page, self.nozzle.name)
        tank_response = self.client.post(tank_post_url, {
            "business_date": self.business_date.isoformat(),
            "shift_label": "Night",
            f"tank_{self.tank.pk}_opening_dip_litres": "1300.00",
            f"tank_{self.tank.pk}_dip": "1234.50",
            f"tank_{self.tank.pk}_depth_cm": "112.25",
            f"tank_{self.tank_two.pk}_opening_dip_litres": "1000.00",
            f"tank_{self.tank_two.pk}_dip": "987.65",
            f"tank_{self.tank_two.pk}_depth_cm": "88.50",
            "save_mode": "continue",
        })
        self.assertRedirects(
            tank_response,
            f"{tank_url}?date={self.business_date.isoformat()}&shift=Night&workflow_saved=tank-reading",
        )
        tank_reading = TankDipReading.objects.get(daily_reading__site=self.site, daily_reading__business_date=self.business_date, tank=self.tank)
        self.assertEqual(str(tank_reading.depth_cm), "112.25")
        reopened_tank_page = self.client.get(tank_url, entry_query)
        self.assertContains(reopened_tank_page, 'value="112.25"')

        duplicate_diesel_tank = Tank.objects.create(site=self.site, name="Tank 3", product=" diesel ")
        Tank.objects.create(site=self.site, name="Tank 4", product="Petrol 95")
        Tank.objects.create(site=self.site, name="Tank 5", product="Petrol 93")
        Tank.objects.create(site=self.site, name="Tank 6", product="Diesel 50 PPM")
        Tank.objects.create(site=self.site, name="Tank 7", product="Diesel 500PPM")
        fuel_sales_url = reverse("fuel-reading-entry", args=[self.site.slug, "fuel-sales"])
        fuel_sales_page = self.client.get(fuel_sales_url, entry_query)
        self.assertContains(fuel_sales_page, "Fuel sales (L)")
        self.assertContains(fuel_sales_page, "Diesel")
        self.assertContains(fuel_sales_page, "Petrol")
        self.assertEqual(fuel_sales_page.content.decode().count('name="fuel_sales_product_1"'), 1)
        for index in range(2, 7):
            self.assertEqual(fuel_sales_page.content.decode().count(f'name="fuel_sales_product_{index}"'), 1)
        for product in ("Petrol 95", "Petrol 93", "Diesel 50 PPM", "Diesel 500PPM"):
            self.assertContains(fuel_sales_page, product)
        self.assertNotContains(fuel_sales_page, duplicate_diesel_tank.name)
        fuel_sales_response = self.client.post(fuel_sales_url + f"?date={self.business_date.isoformat()}&shift=Night", {
            "business_date": self.business_date.isoformat(),
            "shift_label": "Night",
            "fuel_sales_product_1": "123",
            "fuel_sales_product_2": "67.89",
            "fuel_sales_product_3": "10.00",
            "fuel_sales_product_4": "11.00",
            "fuel_sales_product_5": "12.00",
            "fuel_sales_product_6": "13.00",
            "save_mode": "continue",
        })
        self.assertRedirects(
            fuel_sales_response,
            f"{fuel_sales_url}?date={self.business_date.isoformat()}&shift=Night&workflow_saved=fuel-sales",
        )
        reading = DailyFuelReading.objects.get(site=self.site, business_date=self.business_date, shift_label="Night")
        self.assertEqual(reading.fuel_sales, {
            "Diesel": "123",
            "Petrol": "67.89",
            "Petrol 95": "10.00",
            "Petrol 93": "11.00",
            "Diesel 50 PPM": "12.00",
            "Diesel 500PPM": "13.00",
        })
        reopened_fuel_sales = self.client.get(fuel_sales_url, entry_query)
        self.assertContains(reopened_fuel_sales, 'value="123.00"')
        self.assertContains(reopened_fuel_sales, 'value="67.89"')

        mechanical_url = reverse("fuel-reading-entry", args=[self.site.slug, "mechanical-readings"])
        mechanical_post_url = f"{mechanical_url}?date={self.business_date.isoformat()}&shift=Night"
        mechanical_page = self.client.get(mechanical_url, entry_query)
        self.assertContains(mechanical_page, self.nozzle.name)
        self.assertContains(mechanical_page, self.nozzle_two.name)
        self.assertContains(mechanical_page, self.tank_two.name)
        self.assertContains(mechanical_page, "reading-table--compact-inputs")
        self.assertContains(mechanical_page, "reading-nozzle-number")
        self.assertLess(mechanical_page.content.decode().index("Nozzle</th>"), mechanical_page.content.decode().index("Previous</th>"))
        mechanical_response = self.client.post(mechanical_post_url, {
            "business_date": self.business_date.isoformat(),
            "shift_label": "Night",
            "save_mode": "continue",
            f"nozzle_{self.nozzle.pk}_mechanical_opening": "100.00",
            f"nozzle_{self.nozzle.pk}_mechanical": "234.56",
            f"nozzle_{self.nozzle_two.pk}_mechanical_opening": "200.00",
            f"nozzle_{self.nozzle_two.pk}_mechanical": "456.78",
        })
        self.assertRedirects(mechanical_response, f"{mechanical_post_url}&workflow_saved=mechanical-readings", fetch_redirect_response=False)

        electronic_url = reverse("fuel-reading-entry", args=[self.site.slug, "electronic-readings"])
        electronic_post_url = f"{electronic_url}?date={self.business_date.isoformat()}&shift=Night"
        electronic_page = self.client.get(electronic_url, entry_query)
        self.assertContains(electronic_page, self.nozzle.name)
        self.assertContains(electronic_page, self.nozzle_two.name)
        self.assertContains(electronic_page, "reading-table--compact-inputs")
        self.assertContains(fuel_sales_page, "reading-table--compact-inputs")
        electronic_response = self.client.post(electronic_post_url, {
            "business_date": self.business_date.isoformat(),
            "shift_label": "Night",
            "save_mode": "continue",
            f"nozzle_{self.nozzle.pk}_electronic_opening": "300.00",
            f"nozzle_{self.nozzle.pk}_electronic": "345.67",
            f"nozzle_{self.nozzle_two.pk}_electronic_opening": "400.00",
            f"nozzle_{self.nozzle_two.pk}_electronic": "567.89",
        })
        self.assertRedirects(electronic_response, f"{electronic_post_url}&workflow_saved=electronic-readings", fetch_redirect_response=False)

        reading = DailyFuelReading.objects.get(site=self.site, business_date=self.business_date, shift_label="Night")
        self.assertEqual(str(TankDipReading.objects.get(daily_reading=reading, tank=self.tank).dip_litres), "1234.50")
        self.assertEqual(str(TankDipReading.objects.get(daily_reading=reading, tank=self.tank_two).dip_litres), "987.65")
        nozzle_reading = NozzleFuelReading.objects.get(daily_reading=reading, nozzle=self.nozzle)
        self.assertEqual(str(nozzle_reading.mechanical_reading), "234.56")
        self.assertEqual(str(nozzle_reading.electronic_reading), "345.67")
        self.assertEqual(self.site.audit_events.filter(category="Tank Reading").count(), 1)
        self.assertEqual(self.site.audit_events.filter(category="Mechanical Readings").count(), 1)
        self.assertEqual(self.site.audit_events.filter(category="Electronic Readings").count(), 1)
        for reading_type, label in (("tank-reading", "Tank Reading"), ("fuel-sales", "Fuel Sales"), ("mechanical-readings", "Mechanical Readings"), ("electronic-readings", "Electronic Readings")):
            history = self.client.get(reverse("site-form-history", args=[self.site.slug, reading_type]), entry_query)
            self.assertContains(history, f"{label} history")
            self.assertEqual(history.context["events"].count(), 1)

    def test_mechanical_and_electronic_nozzles_are_globally_numeric_sorted(self):
        Nozzle.objects.create(tank=self.tank, name="Nozzle 10")
        Nozzle.objects.create(tank=self.tank_two, name="Nozzle 3")
        for reading_type in ("mechanical-readings", "electronic-readings"):
            response = self.client.get(
                reverse("fuel-reading-entry", args=[self.site.slug, reading_type]),
                {"date": self.business_date.isoformat(), "shift": "Night"},
            )
            html = response.content.decode()
            positions = [html.index(f">{name}</td>") for name in ("Nozzle 1", "Nozzle 2", "Nozzle 3", "Nozzle 10")]
            self.assertEqual(positions, sorted(positions))

    def test_first_site_shift_can_enter_opening_values_for_all_fuel_readings(self):
        tank_url = reverse("fuel-reading-entry", args=[self.site.slug, "tank-reading"])
        mechanical_url = reverse("fuel-reading-entry", args=[self.site.slug, "mechanical-readings"])
        electronic_url = reverse("fuel-reading-entry", args=[self.site.slug, "electronic-readings"])
        entry_query = {"date": self.business_date.isoformat(), "shift": "Day"}

        tank_page = self.client.get(tank_url, entry_query)
        mechanical_page = self.client.get(mechanical_url, entry_query)
        electronic_page = self.client.get(electronic_url, entry_query)
        self.assertNotIn("readonly", tank_page.context["form"].fields[f"tank_{self.tank.pk}_opening_dip_litres"].widget.attrs)
        self.assertNotIn("readonly", mechanical_page.context["form"].fields[f"nozzle_{self.nozzle.pk}_mechanical_opening"].widget.attrs)
        self.assertNotIn("readonly", electronic_page.context["form"].fields[f"nozzle_{self.nozzle.pk}_electronic_opening"].widget.attrs)

        tank_response = self.client.post(tank_url + f"?date={self.business_date.isoformat()}&shift=Day", {
            "business_date": self.business_date.isoformat(),
            "shift_label": "Day",
            f"tank_{self.tank.pk}_opening_dip_litres": "900.00",
            f"tank_{self.tank.pk}_dip": "850.00",
            f"tank_{self.tank.pk}_depth_cm": "80.00",
            f"tank_{self.tank_two.pk}_opening_dip_litres": "1100.00",
            f"tank_{self.tank_two.pk}_dip": "1000.00",
            f"tank_{self.tank_two.pk}_depth_cm": "90.00",
        })
        self.assertEqual(tank_response.status_code, 302)

        mechanical_response = self.client.post(mechanical_url + f"?date={self.business_date.isoformat()}&shift=Day", {
            "business_date": self.business_date.isoformat(),
            "shift_label": "Day",
            f"nozzle_{self.nozzle.pk}_mechanical_opening": "1000.00",
            f"nozzle_{self.nozzle.pk}_mechanical": "1050.00",
            f"nozzle_{self.nozzle_two.pk}_mechanical_opening": "2000.00",
            f"nozzle_{self.nozzle_two.pk}_mechanical": "2050.00",
        })
        self.assertEqual(mechanical_response.status_code, 302)

        electronic_response = self.client.post(electronic_url + f"?date={self.business_date.isoformat()}&shift=Day", {
            "business_date": self.business_date.isoformat(),
            "shift_label": "Day",
            f"nozzle_{self.nozzle.pk}_electronic_opening": "300.00",
            f"nozzle_{self.nozzle.pk}_electronic": "350.00",
            f"nozzle_{self.nozzle_two.pk}_electronic_opening": "400.00",
            f"nozzle_{self.nozzle_two.pk}_electronic": "450.00",
        })
        self.assertEqual(electronic_response.status_code, 302)

        reading = DailyFuelReading.objects.get(site=self.site, business_date=self.business_date, shift_label="Day")
        self.assertEqual(reading.tank_readings.get(tank=self.tank).opening_dip_litres, Decimal("900.00"))
        first_nozzle = reading.nozzle_readings.get(nozzle=self.nozzle)
        self.assertEqual(first_nozzle.mechanical_opening_reading, Decimal("1000.00"))
        self.assertEqual(first_nozzle.electronic_opening_reading, Decimal("300.00"))

        next_shift_query = {"date": self.business_date.isoformat(), "shift": "Night"}
        next_tank_page = self.client.get(tank_url, next_shift_query)
        next_mechanical_page = self.client.get(mechanical_url, next_shift_query)
        next_electronic_page = self.client.get(electronic_url, next_shift_query)
        self.assertIn("readonly", next_tank_page.context["form"].fields[f"tank_{self.tank.pk}_opening_dip_litres"].widget.attrs)
        self.assertIn("readonly", next_mechanical_page.context["form"].fields[f"nozzle_{self.nozzle.pk}_mechanical_opening"].widget.attrs)
        self.assertIn("readonly", next_electronic_page.context["form"].fields[f"nozzle_{self.nozzle.pk}_electronic_opening"].widget.attrs)

        report = self.client.get(reverse("fuel-reports", args=[self.site.slug]), {
            "period": "day",
            "from_date": self.business_date.isoformat(),
            "shift": "Day",
        })
        diesel = next(row for row in report.context["product_rows"] if row["product"] == "Diesel")
        self.assertEqual(diesel["tank_decrease"], Decimal("50.00"))
        self.assertEqual(diesel["mechanical"], Decimal("50.00"))
        self.assertEqual(diesel["electronic"], Decimal("50.00"))

    def test_fuel_readings_show_previous_shift_values_and_differences(self):
        self.site.shift_count = 3
        self.site.save(update_fields=["shift_count"])
        previous_date = self.business_date - timedelta(days=1)
        previous_reading = DailyFuelReading.objects.create(
            site=self.site,
            business_date=previous_date,
            shift_label="Evening",
            created_by=self.user,
            updated_by=self.user,
        )
        TankDipReading.objects.create(daily_reading=previous_reading, tank=self.tank, dip_litres="800.00")
        NozzleFuelReading.objects.create(
            daily_reading=previous_reading,
            nozzle=self.nozzle,
            mechanical_reading="1000.00",
            electronic_reading="700.00",
        )
        current_reading = DailyFuelReading.objects.create(
            site=self.site,
            business_date=self.business_date,
            shift_label="Morning",
            created_by=self.user,
            updated_by=self.user,
        )
        TankDipReading.objects.create(daily_reading=current_reading, tank=self.tank, dip_litres="900.00")
        NozzleFuelReading.objects.create(
            daily_reading=current_reading,
            nozzle=self.nozzle,
            mechanical_reading="1200.00",
            electronic_reading="900.00",
        )
        afternoon_reading = DailyFuelReading.objects.create(
            site=self.site,
            business_date=self.business_date,
            shift_label="Afternoon",
            created_by=self.user,
            updated_by=self.user,
        )
        NozzleFuelReading.objects.create(
            daily_reading=afternoon_reading,
            nozzle=self.nozzle,
            mechanical_reading="1400.00",
            electronic_reading="1100.00",
        )

        tank_url = reverse("fuel-reading-entry", args=[self.site.slug, "tank-reading"])
        tank_page = self.client.get(tank_url, {"date": self.business_date.isoformat(), "shift": "Morning"})
        self.assertContains(tank_page, f'name="tank_{self.tank.pk}_opening_dip_litres"')
        self.assertContains(tank_page, 'value="800.00"')
        self.assertContains(tank_page, 'readonly="readonly" aria-readonly="true"')
        self.assertContains(tank_page, 'value="-100.00" readonly class="reading-difference-field"')
        self.assertContains(tank_page, 'name="tank_')

        mechanical_url = reverse("fuel-reading-entry", args=[self.site.slug, "mechanical-readings"])
        mechanical_page = self.client.get(mechanical_url, {"date": self.business_date.isoformat(), "shift": "Afternoon"})
        self.assertContains(mechanical_page, 'value="1200.00"')
        self.assertContains(mechanical_page, 'value="200.00" readonly class="reading-difference-field"')
        self.assertContains(mechanical_page, 'min="1200.00"')

        electronic_url = reverse("fuel-reading-entry", args=[self.site.slug, "electronic-readings"])
        electronic_page = self.client.get(electronic_url, {"date": self.business_date.isoformat(), "shift": "Afternoon"})
        self.assertContains(electronic_page, 'value="900.00"')
        self.assertContains(electronic_page, 'value="200.00" readonly class="reading-difference-field"')
        self.assertContains(electronic_page, 'min="900.00"')

        for reading_type, field_suffix, lower_value in (
            ("mechanical-readings", "mechanical", "1199.99"),
            ("electronic-readings", "electronic", "899.99"),
        ):
            response = self.client.post(
                reverse("fuel-reading-entry", args=[self.site.slug, reading_type]),
                {
                    "business_date": self.business_date.isoformat(),
                    "shift_label": "Afternoon",
                    f"nozzle_{self.nozzle.pk}_{field_suffix}": lower_value,
                    f"nozzle_{self.nozzle_two.pk}_{field_suffix}": "1500.00",
                },
            )
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, "Reading cannot be below the previous shift reading.")

    def test_fuel_report_labels_tank_shortage_and_meter_variance_direction(self):
        previous_date = self.business_date - timedelta(days=1)
        previous = DailyFuelReading.objects.create(
            site=self.site,
            business_date=previous_date,
            shift_label="Day",
            created_by=self.user,
            updated_by=self.user,
        )
        TankDipReading.objects.create(daily_reading=previous, tank=self.tank, dip_litres="1000.00")
        NozzleFuelReading.objects.create(
            daily_reading=previous,
            nozzle=self.nozzle,
            mechanical_reading="100.00",
            electronic_reading="200.00",
        )
        current = DailyFuelReading.objects.create(
            site=self.site,
            business_date=self.business_date,
            shift_label="Day",
            created_by=self.user,
            updated_by=self.user,
            fuel_sales={"Diesel": "15.00"},
        )
        TankDipReading.objects.create(daily_reading=current, tank=self.tank, dip_litres="980.00")
        NozzleFuelReading.objects.create(
            daily_reading=current,
            nozzle=self.nozzle,
            mechanical_reading="117.00",
            electronic_reading="213.00",
        )

        report = self.client.get(reverse("fuel-reports", args=[self.site.slug]), {
            "period": "day",
            "from_date": self.business_date.isoformat(),
            "shift": "Day",
        })

        self.assertEqual(report.status_code, 200)
        row = report.context["product_rows"][0]
        self.assertEqual(row["tank_vs_sales"], Decimal("5.00"))
        self.assertEqual(row["tank_vs_sales_status"], "Shortage")
        self.assertEqual(row["mechanical_vs_sales"], Decimal("2.00"))
        self.assertEqual(row["mechanical_vs_sales_status"], "Above sales")
        self.assertEqual(row["electronic_vs_sales"], Decimal("-2.00"))
        self.assertEqual(row["electronic_vs_sales_status"], "Below sales")

    def test_fuel_report_adjusts_product_usage_for_deliveries_and_internal_transfers(self):
        self.tank.capacity_litres = "3000.00"
        self.tank.save(update_fields=["capacity_litres"])
        previous_date = self.business_date - timedelta(days=1)
        previous = DailyFuelReading.objects.create(
            site=self.site,
            business_date=previous_date,
            shift_label="Day",
            created_by=self.user,
            updated_by=self.user,
        )
        TankDipReading.objects.create(daily_reading=previous, tank=self.tank, dip_litres="1000.00")
        TankDipReading.objects.create(daily_reading=previous, tank=self.tank_two, dip_litres="2000.00")
        NozzleFuelReading.objects.create(
            daily_reading=previous,
            nozzle=self.nozzle,
            mechanical_reading="1000.00",
            electronic_reading="900.00",
        )
        NozzleFuelReading.objects.create(
            daily_reading=previous,
            nozzle=self.nozzle_two,
            mechanical_reading="2000.00",
            electronic_reading="1900.00",
        )
        FuelBooking.objects.create(
            site=self.site,
            tank=self.tank,
            business_date=self.business_date,
            shift_label="Day",
            delivery_number=1,
            qty_litres="2000.00",
            created_by=self.user,
        )
        FuelTransfer.objects.create(
            site=self.site,
            from_tank=self.tank,
            to_tank=self.tank_two,
            business_date=self.business_date,
            shift_label="Day",
            amount_litres="50.00",
            created_by=self.user,
        )
        current = DailyFuelReading.objects.create(
            site=self.site,
            business_date=self.business_date,
            shift_label="Day",
            created_by=self.user,
            updated_by=self.user,
            fuel_sales={"Diesel": "500.00", "Petrol": "50.00"},
        )
        TankDipReading.objects.create(daily_reading=current, tank=self.tank, dip_litres="2450.00")
        TankDipReading.objects.create(daily_reading=current, tank=self.tank_two, dip_litres="2000.00")
        NozzleFuelReading.objects.create(
            daily_reading=current,
            nozzle=self.nozzle,
            mechanical_reading="1500.00",
            electronic_reading="1400.00",
        )
        NozzleFuelReading.objects.create(
            daily_reading=current,
            nozzle=self.nozzle_two,
            mechanical_reading="2050.00",
            electronic_reading="1950.00",
        )

        report = self.client.get(reverse("fuel-reports", args=[self.site.slug]), {
            "period": "day",
            "from_date": self.business_date.isoformat(),
            "shift": "Day",
        })

        self.assertEqual(report.status_code, 200)
        products = {row["product"]: row for row in report.context["product_rows"]}
        self.assertEqual(products["Diesel"]["booked_in"], Decimal("2000.00"))
        self.assertEqual(products["Diesel"]["tank_decrease"], Decimal("500.00"))
        self.assertEqual(products["Diesel"]["tank_vs_sales"], Decimal("0.00"))
        self.assertEqual(products["Petrol"]["tank_decrease"], Decimal("50.00"))
        self.assertEqual(products["Petrol"]["tank_vs_sales"], Decimal("0.00"))
        self.assertEqual(report.context["transfer_count"], 1)
        self.assertEqual(report.context["transfer_total_litres"], Decimal("50.00"))
        self.assertContains(report, "Internal tank transfers")
        self.assertEqual(len(report.context["report_transfers"]), 1)
        self.assertContains(report, "Tank balances")
        self.assertContains(report, "Print report")
        self.assertContains(report, 'data-print-report')
        balances = {row["tank"].name: row for row in report.context["tank_balances"]}
        product_colors = {row["product_color"] for row in report.context["product_rows"]}
        self.assertEqual(len(product_colors), 2)
        self.assertLess(report.content.decode().index("Tank balances"), report.content.decode().index("Totals by product"))
        self.assertContains(report, "fuel-report-balance")
        for color in product_colors:
            self.assertContains(report, f"fuel-report-product--{color}")
        self.assertEqual(balances[self.tank.name]["tank"].capacity_litres, Decimal("3000.00"))
        self.assertEqual(balances[self.tank.name]["balance"], Decimal("2450.00"))
        self.assertEqual(balances[self.tank.name]["business_date"], self.business_date)
        self.assertNotIn("shift", balances[self.tank.name])

    def test_fuel_report_adjusts_balances_for_transfers_after_latest_dips(self):
        latest_reading = DailyFuelReading.objects.create(
            site=self.site,
            business_date=self.business_date,
            shift_label="Day",
            created_by=self.user,
            updated_by=self.user,
        )
        TankDipReading.objects.create(daily_reading=latest_reading, tank=self.tank, dip_litres="1000.00")
        TankDipReading.objects.create(daily_reading=latest_reading, tank=self.tank_two, dip_litres="500.00")
        transfer = FuelTransfer.objects.create(
            site=self.site,
            from_tank=self.tank,
            to_tank=self.tank_two,
            business_date=self.business_date,
            shift_label="Day",
            amount_litres="125.50",
            created_by=self.user,
        )

        report = self.client.get(reverse("fuel-reports", args=[self.site.slug]), {
            "period": "day",
            "from_date": self.business_date.isoformat(),
            "shift": "Day",
        })

        self.assertEqual(report.status_code, 200)
        balances = {row["tank"].pk: row["balance"] for row in report.context["tank_balances"]}
        self.assertEqual(balances[self.tank.pk], Decimal("874.50"))
        self.assertEqual(balances[self.tank_two.pk], Decimal("625.50"))
        self.assertEqual(report.context["report_transfers"], [transfer])
        report_html = report.content.decode()
        self.assertGreater(report_html.index("Internal tank transfers"), report_html.index("By date and shift"))
        self.assertContains(report, "125.50")

        other_shift_report = self.client.get(reverse("fuel-reports", args=[self.site.slug]), {
            "period": "day",
            "from_date": self.business_date.isoformat(),
            "shift": "Night",
        })
        self.assertContains(other_shift_report, "Internal tank transfers")
        self.assertContains(other_shift_report, "No internal tank transfers were recorded in the selected period and shift.")

    def test_fuel_reports_reconcile_tank_sales_and_nozzle_deltas_by_product_and_shift(self):
        self.site.shift_count = 2
        self.site.save(update_fields=["shift_count"])
        previous_date = self.business_date - timedelta(days=1)
        duplicate_diesel_tank = Tank.objects.create(site=self.site, name="Tank 3", product="Diesel")
        duplicate_diesel_nozzle = Nozzle.objects.create(tank=duplicate_diesel_tank, name="Nozzle 3")

        def save_reading(business_date, shift_label, tank_dips, nozzle_values, fuel_sales):
            reading = DailyFuelReading.objects.create(
                site=self.site,
                business_date=business_date,
                shift_label=shift_label,
                created_by=self.user,
                updated_by=self.user,
                fuel_sales=fuel_sales,
            )
            for tank, dip in zip((self.tank, self.tank_two, duplicate_diesel_tank), tank_dips):
                TankDipReading.objects.create(daily_reading=reading, tank=tank, dip_litres=dip)
            for nozzle, values in zip((self.nozzle, self.nozzle_two, duplicate_diesel_nozzle), nozzle_values):
                NozzleFuelReading.objects.create(
                    daily_reading=reading,
                    nozzle=nozzle,
                    mechanical_reading=values[0],
                    electronic_reading=values[1],
                )

        save_reading(previous_date, "Night", ("1000.00", "2000.00", "5000.00"), (("1000.00", "900.00"), ("2000.00", "1900.00"), ("5000.00", "4500.00")), {})
        save_reading(self.business_date, "Day", ("950.00", "1950.00", "4950.00"), (("1050.00", "950.00"), ("2050.00", "1950.00"), ("5050.00", "4550.00")), {"Diesel": "100.00", "Petrol": "50.00"})
        save_reading(self.business_date, "Night", ("900.00", "1900.00", "4900.00"), (("1100.00", "1000.00"), ("2100.00", "2000.00"), ("5100.00", "4600.00")), {"Diesel": "100.00", "Petrol": "50.00"})

        report_url = reverse("fuel-reports", args=[self.site.slug])
        report = self.client.get(report_url, {"period": "day", "from_date": self.business_date.isoformat()})
        self.assertEqual(report.status_code, 200)
        self.assertContains(report, 'name="from_date"')
        self.assertContains(report, 'name="to_date"')
        self.assertNotContains(report, "Reference date")
        self.assertEqual(report.context["report_start"], self.business_date)
        self.assertEqual(report.context["report_end"], self.business_date)
        self.assertEqual(len(report.context["product_rows"]), 2)
        self.assertEqual(len(report.context["detail_rows"]), 4)
        self.assertEqual([row["shift"] for row in report.context["detail_rows"]], ["Night", "Night", "Day", "Day"])
        self.assertContains(report, "Sales/Dip Variance")
        self.assertContains(report, "Mechanical variance")
        self.assertContains(report, "Electronic variance")
        self.assertContains(report, "Matched")
        for product in report.context["product_rows"]:
            expected_total = Decimal("200.00") if product["product"] == "Diesel" else Decimal("100.00")
            self.assertEqual(product["tank_decrease"], expected_total)
            self.assertEqual(product["fuel_sales"], expected_total)
            self.assertEqual(product["mechanical"], expected_total)
            self.assertEqual(product["electronic"], expected_total)
            for check in ("tank_vs_sales", "mechanical_vs_sales", "electronic_vs_sales", "mechanical_vs_electronic", "tank_vs_mechanical", "tank_vs_electronic"):
                self.assertEqual(product[check], Decimal("0.00"))

        night_report = self.client.get(report_url, {
            "period": "day",
            "from_date": self.business_date.isoformat(),
            "shift": "Night",
        })
        self.assertEqual(len(night_report.context["detail_rows"]), 2)
        self.assertEqual([row["shift"] for row in night_report.context["detail_rows"]], ["Night", "Night"])
        self.assertTrue(all(row["tank_vs_sales"] == 0 for row in night_report.context["detail_rows"]))


class CashUpWorkflowTests(TestCase):
    def setUp(self):
        self.site = Site.objects.create(name="Cash Up Site", currency="ZAR", shift_count=2)
        self.user = User.objects.create_user(username="cashup-user", password="test-pass-123")
        UserProfile.objects.create(user=self.user, role=UserProfile.Role.SITE, site=self.site)
        self.client = Client()
        self.client.force_login(self.user)
        self.business_date = timezone.localdate() - timedelta(days=1)

    def cash_up_url(self, section):
        return reverse("cash-up-entry", args=[self.site.slug, section])

    def cash_up_query(self):
        return {"date": self.business_date.isoformat(), "shift": "Night"}

    def test_airtime_sequence_mismatch_requires_confirmation_and_hq_clear(self):
        url = self.cash_up_url("airtime")
        payload = {
            "business_date": self.business_date.isoformat(),
            "shift_label": "Night",
            "airtime_count": "2",
            "airtime_shift_nr": "352",
            "airtime_shift_nr_2": "254",
            "airtime_slip_1": "10.00",
            "airtime_system_1": "10.00",
            "airtime_loaded_1": "0.00",
            "airtime_slip_2": "10.00",
            "airtime_system_2": "10.00",
            "airtime_loaded_2": "0.00",
            "save_mode": "continue",
        }
        response = self.client.post(f"{url}?date={self.business_date.isoformat()}&shift=Night", payload)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Confirm the Airtime Shift Number sequence before saving.")
        self.assertFalse(CashUpShiftRecord.objects.filter(site=self.site, business_date=self.business_date, shift_label="Night").exists())
        self.assertEqual(AirtimeSequenceAlert.objects.count(), 0)

        confirmed_payload = {**payload, "airtime_sequence_confirmed": "1"}
        confirmed = self.client.post(f"{url}?date={self.business_date.isoformat()}&shift=Night", confirmed_payload)
        self.assertEqual(confirmed.status_code, 302)
        alert = AirtimeSequenceAlert.objects.get(site=self.site)
        self.assertEqual(alert.previous_number, "352")
        self.assertEqual(alert.expected_number, "353")
        self.assertEqual(alert.entered_number, "254")
        self.assertFalse(alert.approved)

        approve_url = reverse("approve-airtime-alert", args=[alert.pk])
        self.assertEqual(self.client.post(approve_url).status_code, 403)
        self.assertFalse(alert.approved)
        self.assertEqual(self.client.get(reverse("hq-dashboard")).status_code, 403)

        hq_user = User.objects.create_user(username="airtime-hq", password="test-pass-123")
        UserProfile.objects.create(user=hq_user, role=UserProfile.Role.HQ)
        self.client.force_login(hq_user)
        hq_dashboard = self.client.get(reverse("hq-dashboard"))
        self.assertContains(hq_dashboard, "Airtime number alert")
        self.assertContains(hq_dashboard, "352")
        self.assertContains(hq_dashboard, "254")
        approved = self.client.post(approve_url)
        self.assertRedirects(approved, reverse("hq-dashboard"), fetch_redirect_response=False)
        alert.refresh_from_db()
        self.assertTrue(alert.approved)
        self.assertEqual(alert.approved_by, hq_user)
        self.assertIsNotNone(alert.approved_at)
        cleared_dashboard = self.client.get(reverse("hq-dashboard"))
        self.assertContains(cleared_dashboard, "0 pending")
        self.assertNotContains(cleared_dashboard, "expected 353")

    def test_card_machine_batch_mismatch_is_sent_to_hq_notification_center(self):
        machine = ManualShopPoint.objects.create(
            site=self.site,
            point_id="CM-1",
            serial_number="CARD-01",
        )
        CashUpShiftRecord.objects.create(
            site=self.site,
            business_date=self.business_date - timedelta(days=1),
            shift_label="Night",
            created_by=self.user,
            values={f"manual_batch_{machine.pk}": "BATCH-009"},
        )
        response = self.client.post(
            f"{self.cash_up_url('manual-shop')}?date={self.business_date.isoformat()}&shift=Night",
            {
                "business_date": self.business_date.isoformat(),
                "shift_label": "Night",
                f"manual_{machine.pk}": "55.25",
                f"manual_batch_{machine.pk}": "BATCH-012",
            },
        )

        self.assertEqual(response.status_code, 302)
        alert = CardMachineBatchSequenceAlert.objects.get(site=self.site, card_machine=machine)
        self.assertEqual(alert.previous_number, "BATCH-009")
        self.assertEqual(alert.expected_number, "BATCH-010")
        self.assertEqual(alert.entered_number, "BATCH-012")
        self.assertFalse(alert.approved)

        other_site = Site.objects.create(name="Other Notification Site", shift_count=2)
        other_record = CashUpShiftRecord.objects.create(
            site=other_site,
            business_date=self.business_date,
            shift_label="Night",
            created_by=self.user,
            values={},
        )
        AirtimeSequenceAlert.objects.create(
            site=other_site,
            cash_up_record=other_record,
            card_index=1,
            previous_number="100",
            expected_number="101",
            entered_number="110",
            flagged_by=self.user,
        )

        hq_user = User.objects.create_user(username="batch-alert-hq", password="batch-alert-test-password")
        UserProfile.objects.create(user=hq_user, role=UserProfile.Role.HQ)
        self.client.force_login(hq_user)
        dashboard = self.client.get(reverse("hq-dashboard"))
        self.assertContains(dashboard, "Notification Center")
        self.assertContains(dashboard, self.site.name)
        self.assertContains(dashboard, other_site.name)
        self.assertContains(dashboard, "Card machine batch number alert")
        self.assertContains(dashboard, "BATCH-010")
        self.assertContains(dashboard, "BATCH-012")
        self.assertContains(dashboard, f"{self.site.name} Notification Center")
        self.assertContains(dashboard, f"{other_site.name} Notification Center")
        self.assertEqual(len(dashboard.context["sites"]), 2)
        self.assertEqual(
            {site.name: len(site.notifications) for site in dashboard.context["sites"]},
            {self.site.name: 1, other_site.name: 1},
        )
        self.assertNotContains(dashboard, 'id="notification-center-heading"')
        self.assertEqual(len(dashboard.context["notification_groups"]), 2)
        self.assertTrue(all(len(group["notifications"]) == 1 for group in dashboard.context["notification_groups"]))

        approved = self.client.post(reverse("approve-card-machine-alert", args=[alert.pk]))
        self.assertRedirects(approved, reverse("hq-dashboard"), fetch_redirect_response=False)
        alert.refresh_from_db()
        self.assertTrue(alert.approved)

        self.client.force_login(self.user)
        corrected = self.client.post(
            f"{self.cash_up_url('manual-shop')}?date={self.business_date.isoformat()}&shift=Night",
            {
                "business_date": self.business_date.isoformat(),
                "shift_label": "Night",
                f"manual_{machine.pk}": "55.25",
                f"manual_batch_{machine.pk}": "BATCH-010",
            },
        )
        self.assertEqual(corrected.status_code, 302)
        self.assertFalse(CardMachineBatchSequenceAlert.objects.filter(cash_up_record=alert.cash_up_record).exists())

    def test_deleted_airtime_card_and_its_hq_alert_are_removed(self):
        previous_date = self.business_date - timedelta(days=1)
        CashUpShiftRecord.objects.create(
            site=self.site,
            business_date=previous_date,
            shift_label="Night",
            created_by=self.user,
            values={"airtime_shift_nr": "352"},
        )
        url = self.cash_up_url("airtime")
        query = f"?date={self.business_date.isoformat()}&shift=Night"
        payload = {
            "business_date": self.business_date.isoformat(),
            "shift_label": "Night",
            "airtime_count": "2",
            "airtime_shift_nr": "353",
            "airtime_shift_nr_2": "355",
            "airtime_slip_1": "10.00",
            "airtime_system_1": "10.00",
            "airtime_loaded_1": "0.00",
            "airtime_slip_2": "5.00",
            "airtime_system_2": "5.00",
            "airtime_loaded_2": "0.00",
            "save_mode": "continue",
        }
        self.assertContains(self.client.get(url, self.cash_up_query()), 'name="airtime_shift_nr"')
        response = self.client.post(url + query, payload)
        self.assertEqual(response.status_code, 200)
        payload["airtime_sequence_confirmed"] = "1"
        self.assertEqual(self.client.post(url + query, payload).status_code, 302)
        self.assertTrue(AirtimeSequenceAlert.objects.filter(card_index=2).exists())

        delete_card_payload = {
            "business_date": self.business_date.isoformat(),
            "shift_label": "Night",
            "airtime_count": "1",
            "airtime_shift_nr": "353",
            "airtime_slip_1": "10.00",
            "airtime_system_1": "10.00",
            "airtime_loaded_1": "0.00",
            "save_mode": "continue",
        }
        self.assertEqual(self.client.post(url + query, delete_card_payload).status_code, 302)
        record = CashUpShiftRecord.objects.get(site=self.site, business_date=self.business_date, shift_label="Night")
        self.assertEqual(record.values["airtime_count"], 1)
        self.assertEqual(record.values["airtime_shift_nr"], "353")
        self.assertNotIn("airtime_shift_nr_2", record.values)
        self.assertNotIn("airtime_slip_2", record.values)
        self.assertFalse(AirtimeSequenceAlert.objects.filter(cash_up_record=record).exists())

    def test_non_airtime_tab_skips_airtime_history_lookup(self):
        with patch("ledger.views._previous_airtime_balance") as airtime_balance_lookup:
            response = self.client.get(self.cash_up_url("cash"), self.cash_up_query())

        self.assertEqual(response.status_code, 200)
        airtime_balance_lookup.assert_not_called()

    def test_cash_up_tabs_are_shown_on_dashboard_and_entry_page(self):
        CashUpAdditional.objects.create(site=self.site, additional_field="Till variance")
        dashboard = self.client.get(
            reverse("site-dashboard", args=[self.site.slug]),
            self.cash_up_query(),
        )
        self.assertEqual(dashboard.status_code, 200)
        self.assertContains(dashboard, reverse("cash-up-reports", args=[self.site.slug]))
        cash_page = self.client.get(self.cash_up_url("cash"), self.cash_up_query())
        self.assertEqual(cash_page.status_code, 200)
        for section, label in (
            ("cash", "Cash"),
            ("vouchers", "Vouchers"),
            ("airtime", "Airtime"),
            ("sales-account", "Account"),
            ("fuel", "Fuel"),
            ("payouts", "Payouts"),
            ("manual-shop", "Card Machines"),
            ("cash-up-additional", "Additional"),
            ("summary", "Summary"),
        ):
            self.assertContains(dashboard, self.cash_up_url(section))
            self.assertContains(cash_page, label)
        self.assertContains(cash_page, "Coins")
        self.assertContains(cash_page, "Safedrops")
        self.assertContains(cash_page, 'class="currency-prefix">ZAR</span>')
        self.assertRegex(cash_page.content.decode(), r"js/cash_up(?:\.[0-9a-f]+)?\.js")
        self.assertNotContains(cash_page, "<h2>Cash</h2>")
        self.assertContains(cash_page, "Save and Continue")
        self.assertContains(cash_page, "Save and Exit")
        self.assertContains(cash_page, ">Return</a>")
        self.assertEqual(cash_page.content.decode().count('value="continue"'), 1)
        self.assertEqual(cash_page.content.decode().count('value="exit"'), 1)
        self.assertNotContains(cash_page, "Save this tab")
        self.assertEqual(cash_page.content.decode().count('value="tab"'), 0)
        cash_page_html = cash_page.content.decode()
        self.assertLess(cash_page_html.index("cash-up-actions--top"), cash_page_html.index('aria-label="Cash up sections"'))
        self.assertContains(cash_page, "cash-up-page-heading")
        self.assertContains(cash_page, "cash-up-form")

    def test_airtime_can_be_disabled_for_a_site(self):
        self.site.use_airtime = False
        self.site.save(update_fields=["use_airtime"])
        CashUpShiftRecord.objects.create(
            site=self.site,
            business_date=self.business_date,
            shift_label="Night",
            created_by=self.user,
            values={"coins": "10.00", "forecourt_total": "10.00", "airtime_slip_1": "5.00"},
        )

        dashboard = self.client.get(reverse("site-dashboard", args=[self.site.slug]), self.cash_up_query())
        cash_page = self.client.get(self.cash_up_url("cash"), self.cash_up_query())
        summary_page = self.client.get(self.cash_up_url("summary"), self.cash_up_query())
        report_page = self.client.get(reverse("cash-up-reports", args=[self.site.slug]), {
            "period": "day",
            "from_date": self.business_date.isoformat(),
        })

        self.assertNotContains(dashboard, self.cash_up_url("airtime"))
        self.assertNotContains(cash_page, self.cash_up_url("airtime"))
        self.assertEqual(self.client.get(self.cash_up_url("airtime"), self.cash_up_query()).status_code, 404)
        self.assertNotContains(summary_page, "Total Airtime Slip")
        self.assertEqual(summary_page.context["summary_accounted_total"], Decimal("10.00"))
        self.assertNotContains(report_page, "Total Airtime Slip")
        self.assertNotContains(report_page, "<th>Airtime Slip</th>")
        self.assertEqual(report_page.context["summary_accounted_total"], Decimal("10.00"))

    def test_cash_up_summary_reconciles_saved_shift_totals_in_site_currency(self):
        additional = CashUpAdditional.objects.create(site=self.site, additional_field="Till variance")
        CashUpShiftRecord.objects.create(
            site=self.site,
            business_date=self.business_date,
            shift_label="Night",
            created_by=self.user,
            values={
                "coins": "30.00",
                "safedrops": "20.00",
                "voucher_1": "6.00",
                "voucher_2": "4.00",
                "sales_account_1": "20.00",
                "arrears_account_1": "10.00",
                "forecourt_total": "130.00",
                "shop_total": "0.00",
                "payout_1": "2.00",
                "eft_1": "15.00",
                "manual_1": "7.00",
                "eft_1": "100.00",
                f"additional_{additional.pk}": "8.00",
                "airtime_slip_1": "3.00",
                "airtime_slip_2": "4.00",
            },
        )

        response = self.client.get(self.cash_up_url("summary"), self.cash_up_query())

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Total Cash")
        self.assertContains(response, "Total Vouchers")
        self.assertContains(response, "Combined Sales and Arrears")
        self.assertNotContains(response, "Total EFT")
        self.assertContains(response, "Total Card Machines")
        self.assertContains(response, "Total Additional")
        self.assertContains(response, "Total Airtime Slip")
        self.assertContains(response, "cash-up-summary-row--airtime")
        self.assertContains(response, "Total Payouts")
        self.assertContains(response, "cash-up-summary-row--payouts")
        self.assertContains(response, "Total Amount Accounted For")
        self.assertContains(response, "Total Sales")
        self.assertContains(response, "Difference (Accounted For - Total Sales)")
        self.assertContains(response, "107.00")
        self.assertContains(response, "130.00")
        self.assertContains(response, "-23.00")
        self.assertContains(response, "7.00")
        summary_html = response.content.decode()
        self.assertLess(summary_html.index("Difference (Accounted For - Total Sales)"), summary_html.index("Total Airtime Slip"))
        self.assertEqual(response.content.decode().count('class="currency-prefix">ZAR</span>'), 10)
        self.assertNotContains(response, "Save and Continue")

    def test_additional_tab_and_summary_amount_follow_site_registration(self):
        record = CashUpShiftRecord.objects.create(
            site=self.site,
            business_date=self.business_date,
            shift_label="Night",
            created_by=self.user,
            values={"forecourt_total": "100.00", "additional_999": "50.00"},
        )
        dashboard = self.client.get(reverse("site-dashboard", args=[self.site.slug]), self.cash_up_query())
        cash_page = self.client.get(self.cash_up_url("cash"), self.cash_up_query())
        summary_page = self.client.get(self.cash_up_url("summary"), self.cash_up_query())
        self.assertNotContains(dashboard, self.cash_up_url("cash-up-additional"))
        self.assertNotContains(cash_page, ">Additional</a>")
        self.assertNotContains(summary_page, "Total Additional")
        self.assertNotContains(summary_page, "50.00")

        additional = CashUpAdditional.objects.create(site=self.site, additional_field="Till variance")
        record.values[f"additional_{additional.pk}"] = "8.00"
        record.save(update_fields=["values", "updated_at"])
        dashboard = self.client.get(reverse("site-dashboard", args=[self.site.slug]), self.cash_up_query())
        cash_page = self.client.get(self.cash_up_url("cash"), self.cash_up_query())
        summary_page = self.client.get(self.cash_up_url("summary"), self.cash_up_query())
        self.assertContains(dashboard, self.cash_up_url("cash-up-additional"))
        self.assertContains(cash_page, ">Additional</a>")
        self.assertContains(summary_page, "Total Additional")
        self.assertContains(summary_page, "8.00")
        self.assertContains(summary_page, "-92.00")

        additional.delete()
        dashboard = self.client.get(reverse("site-dashboard", args=[self.site.slug]), self.cash_up_query())
        cash_page = self.client.get(self.cash_up_url("cash"), self.cash_up_query())
        summary_page = self.client.get(self.cash_up_url("summary"), self.cash_up_query())
        self.assertNotContains(dashboard, self.cash_up_url("cash-up-additional"))
        self.assertNotContains(cash_page, ">Additional</a>")
        self.assertNotContains(summary_page, "Total Additional")
        self.assertNotContains(summary_page, "8.00")
        self.assertContains(summary_page, "100.00")

    def test_cash_up_reports_roll_up_periods_and_filter_by_shift(self):
        week_start = self.business_date - timedelta(days=self.business_date.weekday())
        anchor_date = self.business_date + timedelta(days=1)
        additional = CashUpAdditional.objects.create(site=self.site, additional_field="Till variance")
        records = (
            (week_start, "Day", {"coins": "10.00", "forecourt_total": "100.00", "airtime_slip_1": "5.00", f"additional_{additional.pk}": "2.00"}),
            (week_start, "Night", {"coins": "20.00", "forecourt_total": "200.00", "payout_1": "5.00"}),
            (week_start + timedelta(days=1), "Night", {"coins": "30.00", "forecourt_total": "300.00"}),
        )
        for business_date, shift_label, values in records:
            CashUpShiftRecord.objects.create(
                site=self.site,
                business_date=business_date,
                shift_label=shift_label,
                created_by=self.user,
                values=values,
            )

        report_url = reverse("cash-up-reports", args=[self.site.slug])
        week_report = self.client.get(report_url, {"period": "week", "from_date": anchor_date.isoformat()})
        self.assertEqual(week_report.status_code, 200)
        self.assertContains(week_report, 'name="from_date"')
        self.assertContains(week_report, 'name="to_date"')
        self.assertNotContains(week_report, "Reference date")
        self.assertEqual(week_report.context["report_start"], anchor_date - timedelta(days=7))
        self.assertEqual(week_report.context["report_end"], anchor_date)
        self.assertEqual(week_report.context["summary_accounted_total"], Decimal("67.00"))
        self.assertEqual(week_report.context["summary_total_sales"], Decimal("600.00"))
        self.assertEqual(week_report.context["summary_difference"], Decimal("-533.00"))
        self.assertEqual(week_report.context["summary_airtime_slip_total"], Decimal("5.00"))
        self.assertContains(week_report, "cash-up-summary-row--airtime")
        self.assertLess(week_report.content.decode().index("Difference (Accounted For - Total Sales)"), week_report.content.decode().index("Total Airtime Slip"))
        self.assertContains(week_report, "cash-up-report-detail-section--new-page")
        self.assertContains(week_report, 'data-print-report')
        self.assertContains(week_report, 'class="cash-up-summary-row cash-up-summary-row--difference cash-up-difference--nonzero"')
        self.assertContains(week_report, 'class="cash-up-difference--nonzero"')
        self.assertEqual(len(week_report.context["report_rows"]), 3)
        self.assertEqual([row["shift"] for row in week_report.context["report_rows"]], ["Day", "Night", "Night"])

        single_day_report = self.client.get(report_url, {"period": "day", "from_date": anchor_date.isoformat()})
        self.assertNotContains(single_day_report, "cash-up-report-detail-section--new-page")

        day_report = self.client.get(report_url, {"period": "week", "from_date": anchor_date.isoformat(), "shift": "Day"})
        self.assertEqual(day_report.context["summary_accounted_total"], Decimal("12.00"))
        self.assertEqual(day_report.context["summary_total_sales"], Decimal("100.00"))
        self.assertEqual(len(day_report.context["report_rows"]), 1)

        manual_report = self.client.get(report_url, {
            "period": "manual",
            "from_date": week_start.isoformat(),
            "to_date": week_start.isoformat(),
        })
        self.assertEqual(manual_report.context["summary_accounted_total"], Decimal("37.00"))
        self.assertEqual(manual_report.context["summary_total_sales"], Decimal("300.00"))
        self.assertEqual(len(manual_report.context["report_rows"]), 2)

        zero_date = week_start - timedelta(days=1)
        CashUpShiftRecord.objects.create(
            site=self.site,
            business_date=zero_date,
            shift_label="Day",
            created_by=self.user,
            values={},
        )
        zero_report = self.client.get(report_url, {
            "period": "manual",
            "from_date": zero_date.isoformat(),
            "to_date": zero_date.isoformat(),
        })
        self.assertEqual(zero_report.context["summary_difference"], Decimal("0"))
        self.assertContains(zero_report, 'class="cash-up-summary-row cash-up-summary-row--difference cash-up-difference--zero"')
        self.assertContains(zero_report, 'class="cash-up-difference--zero"')
        previous_month = anchor_date.month - 1 or 12
        previous_month_year = anchor_date.year - (1 if anchor_date.month == 1 else 0)
        previous_month_date = date(
            previous_month_year,
            previous_month,
            min(anchor_date.day, calendar.monthrange(previous_month_year, previous_month)[1]),
        )

        for period, expected_start, expected_end in (
            ("day", anchor_date, anchor_date),
            ("month", previous_month_date, anchor_date),
            ("year", anchor_date.replace(year=anchor_date.year - 1), anchor_date),
        ):
            response = self.client.get(report_url, {"period": period, "from_date": anchor_date.isoformat()})
            self.assertEqual(response.context["report_start"], expected_start)
            self.assertEqual(response.context["report_end"], expected_end)

    def test_airtime_save_and_continue_opens_summary_tab(self):
        response = self.client.post(
            f"{self.cash_up_url('airtime')}?date={self.business_date.isoformat()}&shift=Night",
            {
                "business_date": self.business_date.isoformat(),
                "shift_label": "Night",
                "airtime_shift_nr": "SHIFT-1",
                "airtime_balance_1": "100.00",
                "save_mode": "continue",
            },
        )

        self.assertRedirects(
            response,
            f"{self.cash_up_url('summary')}?date={self.business_date.isoformat()}&shift=Night&saved=airtime&workflow_saved=airtime",
        )

    def test_cash_coins_and_safedrops_are_saved_and_totalled(self):
        response = self.client.post(
            f"{self.cash_up_url('cash')}?date={self.business_date.isoformat()}&shift=Night",
            {
                "business_date": self.business_date.isoformat(),
                "shift_label": "Night",
                "coins": "10.25",
                "safedrops": "2.50",
            },
        )
        self.assertEqual(response.status_code, 302)
        record = CashUpShiftRecord.objects.get(site=self.site, business_date=self.business_date, shift_label="Night")
        self.assertEqual(record.values["coins"], "10.25")
        self.assertEqual(record.values["safedrops"], "2.50")
        reopened = self.client.get(self.cash_up_url("cash"), self.cash_up_query())
        self.assertContains(reopened, "12.75")
        self.assertContains(reopened, 'value="10.25"')

    def test_fuel_tab_saves_forecourt_and_shop_sales_totals(self):
        page = self.client.get(self.cash_up_url("fuel"), self.cash_up_query())
        self.assertEqual(page.status_code, 200)
        fuel_fields = {label: key for key, label in page.context["form"].entry_fields}
        self.assertEqual(fuel_fields, {
            "Total amount Forecourt": "forecourt_total",
            "Total amount Shop": "shop_total",
        })
        self.assertContains(page, "Total Sales")
        self.assertEqual(page.content.decode().count('class="currency-prefix">ZAR</span>'), 3)
        response = self.client.post(
            f"{self.cash_up_url('fuel')}?date={self.business_date.isoformat()}&shift=Night",
            {
                "business_date": self.business_date.isoformat(),
                "shift_label": "Night",
                fuel_fields["Total amount Forecourt"]: "12.50",
                fuel_fields["Total amount Shop"]: "25.25",
            },
        )
        self.assertEqual(response.status_code, 302)
        record = CashUpShiftRecord.objects.get(site=self.site, business_date=self.business_date, shift_label="Night")
        self.assertEqual(record.values["forecourt_total"], "12.50")
        self.assertEqual(record.values["shop_total"], "25.25")
        self.assertEqual(record.values["totals"]["fuel"], "37.75")
        reopened = self.client.get(self.cash_up_url("fuel"), self.cash_up_query())
        self.assertContains(reopened, "37.75")

    def test_vouchers_and_payouts_accept_multiple_rows_and_store_shift_totals(self):
        for section, prefix, count_key, values, expected_total in (
            ("vouchers", "voucher", "voucher_count", ("5.25", "7.00"), "12.25"),
            ("payouts", "payout", "payout_count", ("2.00", "3.50"), "5.50"),
        ):
            page = self.client.get(self.cash_up_url(section), self.cash_up_query())
            self.assertContains(page, f'data-add-repeat="{section}"')
            self.assertContains(page, 'max="100000000"')
            post_data = {
                "business_date": self.business_date.isoformat(),
                "shift_label": "Night",
                count_key: "2",
                f"{prefix}_1": values[0],
                f"{prefix}_2": values[1],
            }
            response = self.client.post(
                f"{self.cash_up_url(section)}?date={self.business_date.isoformat()}&shift=Night",
                post_data,
            )
            self.assertEqual(response.status_code, 302)
            record = CashUpShiftRecord.objects.get(site=self.site, business_date=self.business_date, shift_label="Night")
            self.assertEqual(record.values["totals"][section], expected_total)
            reopened = self.client.get(self.cash_up_url(section), self.cash_up_query())
            self.assertContains(reopened, expected_total)
            self.assertContains(reopened, f'name="{prefix}_2"')

    def test_money_fields_reject_amounts_over_one_hundred_million(self):
        response = self.client.post(
            f"{self.cash_up_url('cash')}?date={self.business_date.isoformat()}&shift=Night",
            {
                "business_date": self.business_date.isoformat(),
                "shift_label": "Night",
                "coins": "100000000.01",
                "safedrops": "0",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Ensure this value is less than or equal to 100000000.")
        self.assertFalse(CashUpShiftRecord.objects.filter(site=self.site, business_date=self.business_date).exists())

    def test_airtime_shift_number_has_no_currency_and_amounts_use_site_currency(self):
        response = self.client.get(self.cash_up_url("airtime"), self.cash_up_query())
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Airtime Shift Number")
        self.assertContains(response, "Airtime Slip")
        self.assertContains(response, "Airtime System")
        self.assertContains(response, "Airtime Balance")
        self.assertContains(response, "Airtime Loaded")
        self.assertContains(response, 'maxlength="10"')
        self.assertContains(response, 'class="airtime-shift-number-input"')
        self.assertContains(response, "Difference")
        first_balance = re.search(r'<input[^>]*name="airtime_balance_1"[^>]*>', response.content.decode()).group()
        self.assertNotIn("readonly", first_balance)
        self.assertEqual(response.content.decode().count('class="currency-prefix">ZAR</span>'), 5)
        self.assertEqual(self.client.post(
            f"{self.cash_up_url('airtime')}?date={self.business_date.isoformat()}&shift=Night",
            {
                "business_date": self.business_date.isoformat(),
                "shift_label": "Night",
                "airtime_shift_nr": "SHIFT-9",
                "airtime_slip": "8.50",
            },
        ).status_code, 302)
        record = CashUpShiftRecord.objects.get(site=self.site, business_date=self.business_date, shift_label="Night")
        self.assertEqual(record.values["airtime_shift_nr"], "SHIFT-9")
        self.assertEqual(record.values["airtime_slip"], "8.50")
        self.assertNotContains(response, "Total Airtime")
        self.assertNotContains(response, "Total Airtime Loaded")

    def test_airtime_difference_is_slip_minus_system(self):
        response = self.client.post(
            f"{self.cash_up_url('airtime')}?date={self.business_date.isoformat()}&shift=Night",
            {
                "business_date": self.business_date.isoformat(),
                "shift_label": "Night",
                "airtime_slip": "2334.00",
                "airtime_system": "2335.00",
            },
        )

        self.assertEqual(response.status_code, 302)
        page = self.client.get(self.cash_up_url("airtime"), self.cash_up_query())
        self.assertContains(page, "-1.00")
        self.assertEqual(page.context["airtime_rows"][0]["difference"], Decimal("-1.00"))

    def test_airtime_first_balance_is_manual_and_later_balances_chain(self):
        CashUpShiftRecord.objects.create(
            site=self.site,
            business_date=self.business_date,
            shift_label="Day",
            created_by=self.user,
            values={"airtime_balance": "100.00"},
        )

        response = self.client.get(self.cash_up_url("airtime"), self.cash_up_query())
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'data-airtime-previous-balance="100.00"')
        first_balance = re.search(r'<input[^>]*name="airtime_balance_1"[^>]*>', response.content.decode()).group()
        first_slip = re.search(r'<input[^>]*name="airtime_slip_1"[^>]*>', response.content.decode()).group()
        self.assertIn("readonly", first_balance)
        self.assertNotIn("readonly", first_slip)

        post_response = self.client.post(
            f"{self.cash_up_url('airtime')}?date={self.business_date.isoformat()}&shift=Night",
            {
                "business_date": self.business_date.isoformat(),
                "shift_label": "Night",
                "airtime_count": "2",
                "airtime_balance_1": "110.00",
                "airtime_slip_1": "20.00",
                "airtime_loaded_1": "5.00",
                "airtime_slip_2": "10.00",
                "airtime_loaded_2": "2.00",
            },
        )
        self.assertEqual(post_response.status_code, 302)
        record = CashUpShiftRecord.objects.get(site=self.site, business_date=self.business_date, shift_label="Night")
        self.assertEqual(record.values["airtime_balance_1"], "85.00")
        self.assertEqual(record.values["airtime_balance_2"], "77.00")

        response = self.client.get(self.cash_up_url("airtime"), self.cash_up_query())
        html = response.content.decode()
        second_balance = re.search(r'<input[^>]*name="airtime_balance_2"[^>]*>', html).group()
        self.assertIn("readonly", second_balance)
        self.assertIn("airtime-balance-readonly", second_balance)

        post_response = self.client.post(
            f"{self.cash_up_url('airtime')}?date={self.business_date.isoformat()}&shift=Night",
            {
                "business_date": self.business_date.isoformat(),
                "shift_label": "Night",
                "airtime_count": "2",
                "airtime_balance_1": "110.00",
                "airtime_slip_1": "20.00",
                "airtime_loaded_1": "5.00",
            },
        )
        self.assertEqual(post_response.status_code, 302)
        record.refresh_from_db()
        self.assertEqual(record.values["airtime_balance_2"], "85.00")

    def test_airtime_starting_balance_follows_one_two_and_three_shift_order(self):
        previous_date = self.business_date - timedelta(days=1)

        def save_record(business_date, shift_label, balance_values):
            CashUpShiftRecord.objects.create(
                site=self.site,
                business_date=business_date,
                shift_label=shift_label,
                created_by=self.user,
                values=balance_values,
            )

        def assert_starting_balance(shift_label, expected, displayed=None):
            response = self.client.get(
                self.cash_up_url("airtime"),
                {"date": self.business_date.isoformat(), "shift": shift_label},
            )
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, f'data-airtime-previous-balance="{expected}"')
            balance_input = re.search(r'<input[^>]*name="airtime_balance_1"[^>]*>', response.content.decode()).group()
            self.assertIn(f'value="{displayed or expected}"', balance_input)

        save_record(previous_date, "Day", {"airtime_balance_1": "11.00", "airtime_balance": "11.00"})
        self.site.shift_count = 1
        self.site.save(update_fields=["shift_count"])
        assert_starting_balance("Day", "11.00")

        CashUpShiftRecord.objects.filter(site=self.site).delete()
        self.site.shift_count = 2
        self.site.save(update_fields=["shift_count"])
        save_record(previous_date, "Night", {"airtime_balance": "90.00"})
        save_record(self.business_date, "Day", {
            "airtime_balance_1": "20.00",
            "airtime_balance_2": "25.00",
            "airtime_balance": "25.00",
            "airtime_slip_1": "5.00",
        })
        save_record(self.business_date, "Night", {"airtime_balance_1": "5670.00", "airtime_balance": "5670.00"})
        assert_starting_balance("Night", "25.00")
        assert_starting_balance("Day", "90.00", "85.00")

        CashUpShiftRecord.objects.filter(site=self.site).delete()
        self.site.shift_count = 3
        self.site.save(update_fields=["shift_count"])
        save_record(previous_date, "Evening", {"airtime_balance": "90.00"})
        save_record(self.business_date, "Morning", {"airtime_balance": "30.00"})
        save_record(self.business_date, "Afternoon", {
            "airtime_balance_1": "31.00",
            "airtime_balance_2": "32.00",
            "airtime_balance": "32.00",
            "airtime_slip_1": "1.00",
        })
        assert_starting_balance("Evening", "32.00")
        assert_starting_balance("Afternoon", "30.00", "29.00")
        assert_starting_balance("Morning", "90.00")

    def test_airtime_multiple_entries_save_and_reload_with_individual_differences(self):
        response = self.client.post(
            f"{self.cash_up_url('airtime')}?date={self.business_date.isoformat()}&shift=Night",
            {
                "business_date": self.business_date.isoformat(),
                "shift_label": "Night",
                "airtime_count": "2",
                "airtime_shift_nr": "SHIFT-1",
                "airtime_shift_nr_2": "SHIFT-2",
                "airtime_balance_1": "50.00",
                "airtime_slip_1": "12.00",
                "airtime_system_1": "10.00",
                "airtime_loaded_1": "20.00",
                "airtime_slip_2": "3.00",
                "airtime_system_2": "4.00",
                "airtime_loaded_2": "5.00",
            },
        )
        self.assertEqual(response.status_code, 302)
        record = CashUpShiftRecord.objects.get(site=self.site, business_date=self.business_date, shift_label="Night")
        self.assertEqual(record.values["airtime_shift_nr"], "SHIFT-1")
        self.assertEqual(record.values["airtime_shift_nr_2"], "SHIFT-2")
        self.assertEqual(record.values["airtime_slip_1"], "12.00")
        self.assertEqual(record.values["airtime_slip_2"], "3.00")
        self.assertEqual(record.values["airtime_balance_1"], "50.00")
        self.assertEqual(record.values["airtime_balance_2"], "52.00")
        self.assertEqual(record.values["airtime_balance"], "52.00")

        response = self.client.get(self.cash_up_url("airtime"), self.cash_up_query())
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'name="airtime_shift_nr"')
        self.assertContains(response, 'name="airtime_shift_nr_2"')
        self.assertContains(response, 'name="airtime_slip_2"')
        self.assertEqual(response.content.decode().count("data-airtime-difference"), 2)
        remove_buttons = re.findall(r'<button class="remove-repeat-row"[^>]*>', response.content.decode())
        self.assertEqual(len(remove_buttons), 2)
        self.assertTrue(all("disabled" not in button for button in remove_buttons))
        self.assertContains(response, "2.00")
        self.assertContains(response, "-1.00")

        response = self.client.post(
            f"{self.cash_up_url('airtime')}?date={self.business_date.isoformat()}&shift=Night",
            {
                "business_date": self.business_date.isoformat(),
                "shift_label": "Night",
                "airtime_count": "2",
                "airtime_shift_nr": "SHIFT-1",
                "airtime_shift_nr_2": "SHIFT-2",
                "airtime_balance_1": "50.00",
                "airtime_slip_1": "12.00",
                "airtime_system_1": "10.00",
                "airtime_loaded_1": "20.00",
                "airtime_slip_2": "3.00",
                "airtime_system_2": "4.00",
                "airtime_loaded_2": "5.00",
            },
        )
        self.assertEqual(response.status_code, 302)
        record.refresh_from_db()
        self.assertEqual(record.values["airtime_balance"], "52.00")

    def test_save_and_continue_saves_current_tab_without_switching_tabs(self):
        response = self.client.post(
            f"{self.cash_up_url('cash')}?date={self.business_date.isoformat()}&shift=Night",
            {
                "business_date": self.business_date.isoformat(),
                "shift_label": "Night",
                "save_mode": "continue",
                "coins": "9.00",
                "safedrops": "4.00",
                "cash_float": "2.50",
            },
        )
        self.assertRedirects(
            response,
            f"{self.cash_up_url('cash')}?date={self.business_date.isoformat()}&shift=Night&saved=cash&workflow_saved=cash",
            fetch_redirect_response=False,
        )
        record = CashUpShiftRecord.objects.get(site=self.site, business_date=self.business_date, shift_label="Night")
        self.assertEqual(record.values["coins"], "9.00")
        self.assertEqual(record.values["totals"]["cash"], "15.50")

    def test_save_and_exit_saves_drafts_from_all_tabs(self):
        all_tab_values = {
            "cash": {"coins": "15.00", "safedrops": "6.00", "cash_float": "2.50"},
            "vouchers": {"voucher_count": "2", "voucher_1": "3.00", "voucher_2": "2.00"},
            "airtime": {"airtime_shift_nr": "SHIFT12345", "airtime_loaded": "11.00"},
        }
        response = self.client.post(
            f"{self.cash_up_url('airtime')}?date={self.business_date.isoformat()}&shift=Night",
            {
                "business_date": self.business_date.isoformat(),
                "shift_label": "Night",
                "save_mode": "exit",
                "airtime_shift_nr": "SHIFT12345",
                "all_tab_values": json.dumps(all_tab_values),
            },
        )
        self.assertRedirects(
            response,
            f"{reverse('site-dashboard', args=[self.site.slug])}?date={self.business_date.isoformat()}&shift=Night&cashup_saved=all&workflow_saved=airtime",
            fetch_redirect_response=False,
        )
        record = CashUpShiftRecord.objects.get(site=self.site, business_date=self.business_date, shift_label="Night")
        self.assertEqual(record.values["coins"], "15.00")
        self.assertEqual(record.values["safedrops"], "6.00")
        self.assertEqual(record.values["cash_float"], "2.50")
        self.assertEqual(record.values["voucher_2"], "2.00")
        self.assertEqual(record.values["airtime_loaded"], "11.00")
        self.assertEqual(record.values["totals"]["cash"], "23.50")
        self.assertEqual(record.values["totals"]["vouchers"], "5.00")

    def test_configured_machine_and_additional_fields_are_dynamic_and_preserved(self):
        manual_point = ManualShopPoint.objects.create(site=self.site, point_id="SHOP-2", serial_number="MANUAL-2")
        additional = CashUpAdditional.objects.create(site=self.site, additional_field="Till variance")
        for section, label in (("manual-shop", "Card Machine MANUAL-2"), ("cash-up-additional", "Till variance")):
            page = self.client.get(self.cash_up_url(section), self.cash_up_query())
            self.assertContains(page, label)
            self.assertContains(page, 'class="cash-up-fields cash-up-fields--stacked"')
            self.assertContains(page, 'data-cash-up-total="')
        self.assertEqual(self.client.get(self.cash_up_url("eft-driveway"), self.cash_up_query()).status_code, 404)
        manual_page = self.client.get(self.cash_up_url("manual-shop"), self.cash_up_query())
        self.assertContains(manual_page, f'name="manual_batch_{manual_point.pk}"')
        self.assertContains(manual_page, 'class="card-machine-entry"')
        self.assertContains(manual_page, "Total From POS")
        self.assertContains(manual_page, 'name="fleet_card_total" value="0.00"')
        self.assertContains(manual_page, 'name="debit_card_total" value="0.00"')
        self.assertEqual(manual_page.content.decode().count('class="currency-prefix">ZAR</span>'), 6)
        self.assertEqual(self.client.post(
            f"{self.cash_up_url('manual-shop')}?date={self.business_date.isoformat()}&shift=Night",
            {
                "business_date": self.business_date.isoformat(),
                "shift_label": "Night",
                f"manual_{manual_point.pk}": "55.25",
                f"manual_batch_{manual_point.pk}": "B-100",
                "fleet_card_total": "12.00",
                "debit_card_total": "8.00",
            },
        ).status_code, 302)
        self.assertEqual(self.client.post(
            f"{self.cash_up_url('cash-up-additional')}?date={self.business_date.isoformat()}&shift=Night",
            {
                "business_date": self.business_date.isoformat(),
                "shift_label": "Night",
                f"additional_{additional.pk}": "3.75",
            },
        ).status_code, 302)
        record = CashUpShiftRecord.objects.get(site=self.site, business_date=self.business_date, shift_label="Night")
        self.assertEqual(record.values[f"manual_{manual_point.pk}"], "55.25")
        self.assertEqual(record.values[f"manual_batch_{manual_point.pk}"], "B-100")
        self.assertEqual(record.values["fleet_card_total"], "12.00")
        self.assertEqual(record.values["debit_card_total"], "8.00")
        self.assertEqual(record.values[f"additional_{additional.pk}"], "3.75")
        record.values["pos_total_credit_card"] = "50.00"
        record.save(update_fields=["values"])
        manual_page = self.client.get(self.cash_up_url("manual-shop"), self.cash_up_query())
        self.assertContains(manual_page, 'data-pos-card-total="70.00">70.00')
        self.assertContains(manual_page, '>75.25</strong>')
        self.assertContains(manual_page, ">5.25</strong>")

    def test_cash_up_section_tabs_are_unsaved_change_targets(self):
        page = self.client.get(self.cash_up_url("cash"), self.cash_up_query())

        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'data-unsaved-return data-cash-up-section="vouchers"')
        self.assertContains(page, 'name="next_section"')

    def test_sales_account_total_and_airtime_difference_start_from_saved_values(self):
        self.client.post(
            f"{self.cash_up_url('sales-account')}?date={self.business_date.isoformat()}&shift=Night",
            {
                "business_date": self.business_date.isoformat(),
                "shift_label": "Night",
                "sales_account_count": "2",
                "sales_account_1": "20.00",
                "sales_account_2": "5.00",
                "arrears_account_count": "2",
                "arrears_account_1": "7.50",
                "arrears_account_2": "2.50",
            },
        )
        sales_page = self.client.get(self.cash_up_url("sales-account"), self.cash_up_query())
        self.assertContains(sales_page, "35.00")
        self.assertContains(sales_page, "25.00")
        self.assertContains(sales_page, "10.00")
        self.assertContains(sales_page, 'class="cash-up-fields cash-up-fields--stacked"')
        self.client.post(
            f"{self.cash_up_url('airtime')}?date={self.business_date.isoformat()}&shift=Night",
            {
                "business_date": self.business_date.isoformat(),
                "shift_label": "Night",
                "airtime_slip": "20.00",
                "airtime_system": "13.75",
            },
        )
        airtime_page = self.client.get(self.cash_up_url("airtime"), self.cash_up_query())
        self.assertContains(airtime_page, "6.25")


class POSClearanceTests(TestCase):
    def setUp(self):
        self.media_root = tempfile.TemporaryDirectory()
        self.addCleanup(self.media_root.cleanup)
        media_override = override_settings(MEDIA_ROOT=self.media_root.name)
        media_override.enable()
        self.addCleanup(media_override.disable)
        self.site = Site.objects.create(name="Clearance Site", shift_count=2)
        self.user = User.objects.create_user(username="pos-clearance-hq", password="test-password")
        UserProfile.objects.create(user=self.user, role=UserProfile.Role.HQ)
        self.client = Client()
        self.client.force_login(self.user)

    def create_pdf(self, business_date, uploaded_at=None):
        attachment = POSReportAttachment.objects.create(
            site=self.site,
            business_date=business_date,
            shift_label="Night",
            uploaded_by=self.user,
            uploaded_at=uploaded_at or timezone.now(),
        )
        attachment.pdf.save(
            f"{business_date.isoformat()}.pdf",
            ContentFile(b"%PDF-test"),
            save=True,
        )
        if uploaded_at is not None:
            attachment.uploaded_at = uploaded_at
            attachment.save(update_fields=["uploaded_at"])
        return attachment

    def test_date_clearance_deletes_only_selected_pdf_and_preserves_import_data(self):
        target = self.create_pdf(date(2026, 10, 6))
        keep = self.create_pdf(date(2026, 10, 7))
        record = CashUpShiftRecord.objects.create(
            site=self.site,
            business_date=date(2026, 10, 6),
            shift_label="Night",
            created_by=self.user,
            values={"forecourt_total": "100.00"},
        )
        target_path = target.pdf.path
        keep_path = keep.pdf.path

        response = self.client.post(reverse("pos-clearance", args=[self.site.slug]), {
            "action": "clear_date",
            "business_date": "2026-10-06",
            "confirm": "on",
        })

        self.assertRedirects(response, reverse("pos-clearance", args=[self.site.slug]), fetch_redirect_response=False)
        target.refresh_from_db()
        keep.refresh_from_db()
        record.refresh_from_db()
        self.assertFalse(target.pdf)
        self.assertTrue(keep.pdf)
        self.assertFalse(os.path.exists(target_path))
        self.assertTrue(os.path.exists(keep_path))
        self.assertEqual(POSReportAttachment.objects.count(), 2)
        self.assertEqual(record.values["forecourt_total"], "100.00")
        dashboard = self.client.get(reverse("hq-dashboard"))
        self.assertContains(dashboard, "POS Clearance (1)")

    def test_retention_clearance_removes_only_pdfs_older_than_selected_days(self):
        old_attachment = self.create_pdf(date(2026, 9, 1), timezone.now() - timedelta(days=40))
        recent_attachment = self.create_pdf(date(2026, 10, 7))
        old_path = old_attachment.pdf.path
        recent_path = recent_attachment.pdf.path

        response = self.client.post(reverse("pos-clearance", args=[self.site.slug]), {
            "action": "keep_days",
            "keep_days": "30",
            "confirm": "on",
        })

        self.assertEqual(response.status_code, 302)
        old_attachment.refresh_from_db()
        recent_attachment.refresh_from_db()
        self.assertFalse(old_attachment.pdf)
        self.assertTrue(recent_attachment.pdf)
        self.assertFalse(os.path.exists(old_path))
        self.assertTrue(os.path.exists(recent_path))

    def test_clear_all_removes_only_pdf_files_and_keeps_attachment_rows(self):
        attachments = [self.create_pdf(date(2026, 10, day)) for day in (6, 7)]

        response = self.client.post(reverse("pos-clearance", args=[self.site.slug]), {
            "action": "clear_all",
            "confirm": "on",
        })

        self.assertEqual(response.status_code, 302)
        for attachment in attachments:
            attachment.refresh_from_db()
            self.assertFalse(attachment.pdf)
        self.assertEqual(POSReportAttachment.objects.count(), 2)
