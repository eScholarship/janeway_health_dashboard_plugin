"""
Tests for the Janeway Health Dashboard plugin.
"""

import io
from contextlib import redirect_stdout
from datetime import timedelta
from unittest.mock import patch

from django.contrib import admin as django_admin
from django.contrib.auth.models import AnonymousUser
from django.http import HttpResponse
from django.test import RequestFactory, SimpleTestCase, TestCase
from django.urls import resolve, reverse
from django.utils import timezone

from core.models import (
    AccountRole,
    Role,
    Setting,
    SettingGroup,
    SettingValue,
    WorkflowElement,
    WorkflowLog,
)
from journal.models import Issue
from review.models import ReviewAssignment, ReviewRound
from submission.models import Article
from utils import models as utils_models
from utils.testing import helpers

from plugins.health_dashboard import admin as plugin_admin  # noqa: F401  (ensures registration)
from plugins.health_dashboard import plugin_settings, urls, views
from plugins.health_dashboard.models import Category, JournalCategory

SETTING_GROUP = "plugin:health_dashboard"

# Plugin-wide defaults (journal=None). In production these come from
# install/settings.json; the tests define their own so they are self-contained.
DEFAULT_SETTINGS = {
    "dashboard_include": "on",
    "threshold_unassigned_days": "30",
    "threshold_login_days": "30",
    "threshold_review_days": "14",
    "threshold_stalled_days": "60",
    "publication_frequency": "4",
}


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------


def days_ago(n):
    return timezone.now() - timedelta(days=n)


def set_setting(name, value, journal=None):
    group, _ = SettingGroup.objects.get_or_create(name=SETTING_GROUP)
    setting, _ = Setting.objects.get_or_create(
        name=name,
        group=group,
        defaults={"types": "text", "pretty_name": name, "description": name},
    )
    SettingValue.objects.update_or_create(
        setting=setting, journal=journal, defaults={"value": value}
    )


def make_article(journal, stage, **fields):
    """Create an article, then force stage/date fields with update() so that
    nothing in Article.save() can overwrite them."""
    article = Article.objects.create(journal=journal, title=f"{stage} article")
    Article.objects.filter(pk=article.pk).update(stage=stage, **fields)
    article.refresh_from_db()
    return article


def add_workflow_log(article, n_days_ago):
    element, _ = WorkflowElement.objects.get_or_create(
        journal=article.journal,
        element_name="health_dashboard_test",
        defaults={
            "handshake_url": "x",
            "jump_url": "x",
            "stage": "x",
            "article_url": False,
            "order": 0,
        },
    )
    log = WorkflowLog.objects.create(article=article, element=element)
    WorkflowLog.objects.filter(pk=log.pk).update(timestamp=days_ago(n_days_ago))
    return log


def add_review(article, reviewer, editor, complete, completed_days_ago=None):
    review_round, _ = ReviewRound.objects.get_or_create(article=article, round_number=1)
    return ReviewAssignment.objects.create(
        article=article,
        reviewer=reviewer,
        editor=editor,
        review_round=review_round,
        date_due=timezone.now().date() + timedelta(days=7),
        is_complete=complete,
        date_complete=(
            days_ago(completed_days_ago) if completed_days_ago is not None else None
        ),
    )


# --------------------------------------------------------------------------
# get_setting (pure function)
# --------------------------------------------------------------------------


class GetSettingTests(SimpleTestCase):
    def test_journal_value_overrides_default(self):
        self.assertEqual(views.get_setting({"a": "1"}, {"a": "2"}, "a"), "1")

    def test_falls_back_to_default(self):
        self.assertEqual(views.get_setting({}, {"a": "2"}, "a"), "2")

    def test_falsy_journal_value_still_overrides_default(self):
        # An empty string is how a switched-off boolean setting is stored.
        self.assertEqual(views.get_setting({"a": ""}, {"a": "on"}, "a"), "")


# --------------------------------------------------------------------------
# Dashboard view
# --------------------------------------------------------------------------


class DashboardTestBase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.press = helpers.create_press()
        cls.journal_one, cls.journal_two = helpers.create_journals()

        cls.editor_role, _ = Role.objects.get_or_create(
            name="Editor", defaults={"slug": "editor"}
        )
        cls.author_role, _ = Role.objects.get_or_create(
            name="Author", defaults={"slug": "author"}
        )

        for name, value in DEFAULT_SETTINGS.items():
            set_setting(name, value)

        cls.staff = helpers.create_user("staff@example.org")
        cls.staff.is_staff = True
        cls.staff.is_active = True
        cls.staff.save()

        cls.reviewer_one = helpers.create_user("reviewer1@example.org")
        cls.reviewer_two = helpers.create_user("reviewer2@example.org")

    # -- utilities ---------------------------------------------------------

    def call_dashboard(self, user=None):
        request = RequestFactory().get("/plugins/health_dashboard/dashboard/")
        request.user = self.staff if user is None else user
        with patch.object(
            views, "render", return_value=HttpResponse("ok")
        ) as render_mock:
            response = views.dashboard(request)
        return response, render_mock

    def get_context(self):
        response, render_mock = self.call_dashboard()
        self.assertEqual(response.status_code, 200)
        return render_mock.call_args[0][2]

    def results_by_journal(self):
        context = self.get_context()
        return {r["journal"].pk: r for r in context["results"]}

    def result_for(self, journal):
        return self.results_by_journal()[journal.pk]

    def make_editor(self, email, journal, login_days_ago=None, role=None):
        user = helpers.create_user(email)
        AccountRole.objects.create(
            user=user, journal=journal, role=role or self.editor_role
        )
        if login_days_ago is not None:
            type(user).objects.filter(pk=user.pk).update(
                last_login=days_ago(login_days_ago)
            )
        user.refresh_from_db()
        return user


class DashboardAccessTests(DashboardTestBase):
    def test_anonymous_user_is_redirected_to_login(self):
        response, render_mock = self.call_dashboard(user=AnonymousUser())
        self.assertEqual(response.status_code, 302)
        self.assertIn("login", response["Location"])
        render_mock.assert_not_called()

    def test_non_staff_user_is_redirected_to_login(self):
        user = helpers.create_user("regular@example.org")
        response, render_mock = self.call_dashboard(user=user)
        self.assertEqual(response.status_code, 302)
        self.assertIn("login", response["Location"])
        render_mock.assert_not_called()

    def test_inactive_staff_user_is_redirected_to_login(self):
        user = helpers.create_user("inactive@example.org")
        user.is_staff = True
        user.is_active = False
        user.save()
        response, render_mock = self.call_dashboard(user=user)
        self.assertEqual(response.status_code, 302)
        render_mock.assert_not_called()

    def test_staff_user_gets_dashboard(self):
        response, render_mock = self.call_dashboard()
        self.assertEqual(response.status_code, 200)
        render_mock.assert_called_once()
        self.assertEqual(render_mock.call_args[0][1], "health_dashboard/dashboard.html")


class DashboardContextTests(DashboardTestBase):
    def test_context_basics(self):
        context = self.get_context()
        self.assertEqual(context["plugin_name"], plugin_settings.PLUGIN_NAME)
        self.assertIn("results", context)
        self.assertIn("all_categories", context)

    def test_all_categories_in_context(self):
        a = Category.objects.create(label="Humanities")
        b = Category.objects.create(label="Sciences")
        context = self.get_context()
        self.assertCountEqual(context["all_categories"], [a, b])

    def test_journal_categories_in_result(self):
        humanities = Category.objects.create(label="Humanities")
        sciences = Category.objects.create(label="Sciences")
        JournalCategory.objects.create(journal=self.journal_one, category=humanities)
        JournalCategory.objects.create(journal=self.journal_one, category=sciences)
        JournalCategory.objects.create(journal=self.journal_two, category=sciences)

        results = self.results_by_journal()
        self.assertCountEqual(
            results[self.journal_one.pk]["categories"], ["Humanities", "Sciences"]
        )
        self.assertCountEqual(results[self.journal_two.pk]["categories"], ["Sciences"])

    def test_empty_install_returns_zeroed_indicators(self):
        result = self.result_for(self.journal_one)
        self.assertEqual(result["total_unassigned"], 0)
        self.assertEqual(result["days_unassigned"], 0)
        self.assertEqual(result["total_in_review"], 0)
        self.assertEqual(result["total_reviews_stalled"], 0)
        self.assertEqual(result["total_incomplete"], 0)
        self.assertEqual(result["total_stalled"], 0)
        self.assertEqual(result["annual_peer_reviewed"], 0)
        self.assertEqual(result["cadence"], 0)


class DashboardInclusionTests(DashboardTestBase):
    def test_journals_included_by_default(self):
        results = self.results_by_journal()
        self.assertIn(self.journal_one.pk, results)
        self.assertIn(self.journal_two.pk, results)

    def test_journal_can_opt_out(self):
        set_setting("dashboard_include", "", journal=self.journal_two)
        results = self.results_by_journal()
        self.assertIn(self.journal_one.pk, results)
        self.assertNotIn(self.journal_two.pk, results)

    def test_default_can_opt_everyone_out_and_journal_can_opt_in(self):
        set_setting("dashboard_include", "")
        set_setting("dashboard_include", "on", journal=self.journal_one)
        results = self.results_by_journal()
        self.assertIn(self.journal_one.pk, results)
        self.assertNotIn(self.journal_two.pk, results)


class UnassignedArticlesTests(DashboardTestBase):
    def test_counts_only_stale_unassigned_articles(self):
        make_article(self.journal_one, "Unassigned", date_submitted=days_ago(40))
        make_article(self.journal_one, "Unassigned", date_submitted=days_ago(90))
        # Not stale yet (threshold is 30 days)
        make_article(self.journal_one, "Unassigned", date_submitted=days_ago(5))
        # Old, but not in the Unassigned stage
        make_article(self.journal_one, "Assigned", date_submitted=days_ago(100))
        # Stale, but in a different journal
        make_article(self.journal_two, "Unassigned", date_submitted=days_ago(200))

        result = self.result_for(self.journal_one)
        self.assertEqual(result["total_unassigned"], 2)
        self.assertEqual(result["days_unassigned"], 90)

    def test_journal_threshold_overrides_default(self):
        make_article(self.journal_one, "Unassigned", date_submitted=days_ago(40))
        make_article(self.journal_two, "Unassigned", date_submitted=days_ago(40))
        set_setting("threshold_unassigned_days", "365", journal=self.journal_one)

        results = self.results_by_journal()
        self.assertEqual(results[self.journal_one.pk]["total_unassigned"], 0)
        self.assertEqual(results[self.journal_one.pk]["days_unassigned"], 0)
        self.assertEqual(results[self.journal_two.pk]["total_unassigned"], 1)


class LastEditorLoginTests(DashboardTestBase):
    def test_reports_most_recent_editor_login(self):
        self.make_editor("old@example.org", self.journal_one, login_days_ago=10)
        recent = self.make_editor(
            "recent@example.org", self.journal_one, login_days_ago=3
        )

        result = self.result_for(self.journal_one)
        self.assertEqual(result["last_editor"], recent)
        self.assertEqual(result["days_since_login"], 3)
        self.assertEqual(result["login_threshold"], 30)

    def test_ignores_editors_who_never_logged_in(self):
        self.make_editor("never@example.org", self.journal_one, login_days_ago=None)
        logged_in = self.make_editor(
            "active@example.org", self.journal_one, login_days_ago=12
        )

        result = self.result_for(self.journal_one)
        self.assertEqual(result["last_editor"], logged_in)
        self.assertEqual(result["days_since_login"], 12)

    def test_ignores_non_editor_roles(self):
        editor = self.make_editor("ed@example.org", self.journal_one, login_days_ago=20)
        self.make_editor(
            "author@example.org",
            self.journal_one,
            login_days_ago=1,
            role=self.author_role,
        )

        result = self.result_for(self.journal_one)
        self.assertEqual(result["last_editor"], editor)
        self.assertEqual(result["days_since_login"], 20)

    def test_ignores_editors_of_other_journals(self):
        editor = self.make_editor(
            "ed1@example.org", self.journal_one, login_days_ago=20
        )
        self.make_editor("ed2@example.org", self.journal_two, login_days_ago=1)

        result = self.result_for(self.journal_one)
        self.assertEqual(result["last_editor"], editor)

    def test_no_editors_have_logged_in(self):
        result = self.result_for(self.journal_one)
        self.assertEqual(result["last_editor"], "No editors have logged in")
        self.assertIsNone(result["days_since_login"])

    def test_login_threshold_override(self):
        set_setting("threshold_login_days", "7", journal=self.journal_one)
        results = self.results_by_journal()
        self.assertEqual(results[self.journal_one.pk]["login_threshold"], 7)
        self.assertEqual(results[self.journal_two.pk]["login_threshold"], 30)


class StalledAfterReviewsTests(DashboardTestBase):
    def test_counts_only_articles_whose_reviews_are_all_complete_and_old(self):
        # Stalled: all reviews complete, last one finished 20 days ago (> 14)
        stalled = make_article(self.journal_one, "Under Review")
        add_review(stalled, self.reviewer_one, self.staff, True, completed_days_ago=30)
        add_review(stalled, self.reviewer_two, self.staff, True, completed_days_ago=20)

        # Recently completed (5 days) -> not stalled yet
        recent = make_article(self.journal_one, "Under Review")
        add_review(recent, self.reviewer_one, self.staff, True, completed_days_ago=5)

        # One review still outstanding -> not stalled
        pending = make_article(self.journal_one, "Under Review")
        add_review(pending, self.reviewer_one, self.staff, True, completed_days_ago=40)
        add_review(pending, self.reviewer_two, self.staff, False)

        # No review assignments at all -> not counted as stalled
        make_article(self.journal_one, "Under Review")

        # Complete and old, but a different stage
        other_stage = make_article(self.journal_one, "Accepted")
        add_review(
            other_stage, self.reviewer_one, self.staff, True, completed_days_ago=60
        )

        # Complete and old, but in another journal
        other_journal = make_article(self.journal_two, "Under Review")
        add_review(
            other_journal, self.reviewer_one, self.staff, True, completed_days_ago=60
        )

        result = self.result_for(self.journal_one)
        self.assertEqual(result["total_in_review"], 4)
        self.assertEqual(result["total_reviews_stalled"], 1)

    def test_review_threshold_override(self):
        article = make_article(self.journal_one, "Under Review")
        add_review(article, self.reviewer_one, self.staff, True, completed_days_ago=20)

        self.assertEqual(self.result_for(self.journal_one)["total_reviews_stalled"], 1)

        set_setting("threshold_review_days", "60", journal=self.journal_one)
        self.assertEqual(self.result_for(self.journal_one)["total_reviews_stalled"], 0)


class StalledArticlesTests(DashboardTestBase):
    def test_counts_incomplete_articles_with_no_recent_activity(self):
        # Stalled: last log 90 days ago (threshold 60)
        stalled = make_article(self.journal_one, "Typesetting")
        add_workflow_log(stalled, 90)

        # Active: recent log
        active = make_article(self.journal_one, "Proofing")
        add_workflow_log(active, 10)

        # Old log plus a recent one -> the most recent wins, so not stalled
        mixed = make_article(self.journal_one, "Assigned")
        add_workflow_log(mixed, 100)
        add_workflow_log(mixed, 2)

        # Incomplete stage but with no workflow log at all
        make_article(self.journal_one, "Accepted")

        # Old logs, but not in an incomplete stage
        unassigned = make_article(self.journal_one, "Unassigned")
        add_workflow_log(unassigned, 200)
        published = make_article(self.journal_one, "Published")
        add_workflow_log(published, 200)

        # Stalled, but in another journal
        elsewhere = make_article(self.journal_two, "Typesetting")
        add_workflow_log(elsewhere, 200)

        result = self.result_for(self.journal_one)
        self.assertEqual(result["total_incomplete"], 4)
        self.assertEqual(result["total_stalled"], 1)

    def test_every_incomplete_stage_is_checked(self):
        for stage in views.incomplete_stages:
            with self.subTest(stage=stage):
                article = make_article(self.journal_one, stage)
                add_workflow_log(article, 120)

        result = self.result_for(self.journal_one)
        self.assertEqual(result["total_incomplete"], len(views.incomplete_stages))
        self.assertEqual(result["total_stalled"], len(views.incomplete_stages))

    def test_articles_without_workflow_logs_are_not_counted_as_stalled(self):
        make_article(self.journal_one, "Typesetting")
        result = self.result_for(self.journal_one)
        self.assertEqual(result["total_incomplete"], 1)
        self.assertEqual(result["total_stalled"], 0)

    def test_stalled_threshold_override(self):
        article = make_article(self.journal_one, "Typesetting")
        add_workflow_log(article, 90)
        set_setting("threshold_stalled_days", "120", journal=self.journal_one)
        self.assertEqual(self.result_for(self.journal_one)["total_stalled"], 0)


class AnnualPeerReviewedTests(DashboardTestBase):
    def test_counts_peer_reviewed_publications_in_last_year(self):
        make_article(
            self.journal_one,
            "Published",
            peer_reviewed=True,
            date_published=days_ago(10),
        )
        make_article(
            self.journal_one,
            "Published",
            peer_reviewed=True,
            date_published=days_ago(300),
        )
        # Not peer reviewed
        make_article(
            self.journal_one,
            "Published",
            peer_reviewed=False,
            date_published=days_ago(10),
        )
        # Published more than a year ago
        make_article(
            self.journal_one,
            "Published",
            peer_reviewed=True,
            date_published=days_ago(400),
        )
        # Not published yet
        make_article(
            self.journal_one,
            "Accepted",
            peer_reviewed=True,
            date_published=days_ago(10),
        )
        # Different journal
        make_article(
            self.journal_two,
            "Published",
            peer_reviewed=True,
            date_published=days_ago(10),
        )

        results = self.results_by_journal()
        self.assertEqual(results[self.journal_one.pk]["annual_peer_reviewed"], 2)
        self.assertEqual(results[self.journal_two.pk]["annual_peer_reviewed"], 1)


class CadenceTests(DashboardTestBase):
    def make_issue(self, journal, n_days_ago, number):
        issue = Issue.objects.create(journal=journal, volume=1, issue=str(number))
        Issue.objects.filter(pk=issue.pk).update(date=days_ago(n_days_ago))
        return issue

    def test_counts_issues_published_in_last_year(self):
        self.make_issue(self.journal_one, 30, 1)
        self.make_issue(self.journal_one, 100, 2)
        self.make_issue(self.journal_one, 400, 3)  # too old
        self.make_issue(self.journal_one, -30, 4)  # scheduled for the future
        self.make_issue(self.journal_two, 30, 1)  # other journal

        results = self.results_by_journal()
        self.assertEqual(results[self.journal_one.pk]["cadence"], 2)
        self.assertEqual(results[self.journal_two.pk]["cadence"], 1)

    def test_publication_frequency_is_an_int_and_can_be_overridden(self):
        set_setting("publication_frequency", "12", journal=self.journal_one)
        results = self.results_by_journal()
        self.assertEqual(results[self.journal_one.pk]["publication_frequency"], 12)
        self.assertEqual(results[self.journal_two.pk]["publication_frequency"], 4)


# --------------------------------------------------------------------------
# plugin_settings
# --------------------------------------------------------------------------


class PluginSettingsTests(TestCase):
    def install(self):
        with patch.object(plugin_settings, "update_settings") as update_mock:
            with redirect_stdout(io.StringIO()) as out:
                plugin_settings.install()
        return update_mock, out.getvalue()

    def test_metadata(self):
        self.assertEqual(plugin_settings.SHORT_NAME, "health_dashboard")
        self.assertEqual(plugin_settings.DISPLAY_NAME, "Health Dashboard")
        self.assertTrue(plugin_settings.VERSION)

    def test_manager_url_matches_a_url_name(self):
        self.assertEqual(
            reverse(plugin_settings.MANAGER_URL, urlconf=urls),
            "/dashboard/",
        )

    def test_install_creates_press_wide_enabled_plugin(self):
        update_mock, output = self.install()

        plugin = utils_models.Plugin.objects.get(name=plugin_settings.SHORT_NAME)
        self.assertTrue(plugin.press_wide)
        self.assertTrue(plugin.enabled)
        self.assertEqual(plugin.version, plugin_settings.VERSION)
        self.assertEqual(plugin.display_name, plugin_settings.DISPLAY_NAME)
        self.assertIn("installed", output)

    def test_install_loads_default_settings(self):
        update_mock, _ = self.install()
        update_mock.assert_called_once_with(
            file_path="plugins/health_dashboard/install/settings.json"
        )

    def test_install_is_idempotent(self):
        self.install()
        _, output = self.install()
        self.assertEqual(
            utils_models.Plugin.objects.filter(name=plugin_settings.SHORT_NAME).count(),
            1,
        )
        self.assertIn("already installed", output)

    def test_install_upgrades_version_and_display_name(self):
        utils_models.Plugin.objects.create(
            name=plugin_settings.SHORT_NAME,
            press_wide=True,
            enabled=False,
            version="0.1",
            display_name="Old name",
        )
        self.install()

        plugin = utils_models.Plugin.objects.get(name=plugin_settings.SHORT_NAME)
        self.assertEqual(plugin.version, plugin_settings.VERSION)
        self.assertEqual(plugin.display_name, plugin_settings.DISPLAY_NAME)
        # An upgrade must not silently re-enable a plugin an admin turned off.
        self.assertFalse(plugin.enabled)

    def test_hook_registry_is_a_noop(self):
        self.assertIsNone(plugin_settings.hook_registry())


# --------------------------------------------------------------------------
# URLs, models, forms, admin
# --------------------------------------------------------------------------


class UrlTests(SimpleTestCase):
    def test_dashboard_url_resolves_to_view(self):
        match = resolve("/dashboard/", urlconf=urls)
        self.assertEqual(match.func, views.dashboard)
        self.assertEqual(match.url_name, "dashboard")

    def test_dashboard_url_requires_trailing_slash(self):
        from django.urls import Resolver404

        with self.assertRaises(Resolver404):
            resolve("/dashboard", urlconf=urls)


class ModelTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        helpers.create_press()
        cls.journal_one, cls.journal_two = helpers.create_journals()

    def test_category_str(self):
        self.assertEqual(str(Category(label="Humanities")), "Humanities")

    def test_journal_category_str(self):
        category = Category.objects.create(label="Humanities")
        jc = JournalCategory.objects.create(journal=self.journal_one, category=category)
        self.assertEqual(str(jc), f"{self.journal_one}: {category}")

    def test_deleting_category_cascades_to_journal_categories(self):
        category = Category.objects.create(label="Humanities")
        JournalCategory.objects.create(journal=self.journal_one, category=category)
        category.delete()
        self.assertEqual(JournalCategory.objects.count(), 0)

    def test_deleting_journal_cascades_to_journal_categories(self):
        category = Category.objects.create(label="Humanities")
        JournalCategory.objects.create(journal=self.journal_two, category=category)
        JournalCategory.objects.filter(journal=self.journal_two).delete()
        self.assertTrue(Category.objects.filter(pk=category.pk).exists())
        self.assertEqual(JournalCategory.objects.count(), 0)


class AdminRegistrationTests(SimpleTestCase):
    def test_models_registered_in_admin(self):
        self.assertIn(Category, django_admin.site._registry)
        self.assertIn(JournalCategory, django_admin.site._registry)
