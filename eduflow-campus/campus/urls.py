from django.urls import path

from . import account_views, catalog, common
from .excel_views import urlpatterns as excel_patterns
from .journal_views import urlpatterns as journal_patterns
from .ratings import urlpatterns as rating_patterns
from .exam_views import urlpatterns as exam_patterns
from .learning_views import urlpatterns as learning_patterns
from .calendar_views import urlpatterns as calendar_patterns

urlpatterns = [
    path("", catalog.home, name="home"),
    path("profile/", common.profile, name="profile"),
    path("profile/password/", account_views.change_password, name="change-password"),
    path("notifications/", common.notifications, name="notifications"),
    path("academic/", catalog.catalog, name="catalog"),
    path("academic/<slug:section>/", catalog.catalog, name="catalog-section"),
    path("academic/<slug:section>/new/", catalog.catalog, {"edit": True}, name="catalog-create"),
    path("academic/<slug:section>/<int:pk>/", catalog.catalog, {"edit": True}, name="catalog-edit"),
    path("operations/", catalog.catalog, {"technical": True}, name="technical"),
    path("operations/accounts/", account_views.account_list, name="account-list"),
    path("operations/accounts/<int:pk>/", account_views.edit_account, name="account-edit"),
    path("operations/accounts/<int:pk>/password/", account_views.reset_account_password, name="account-reset-password"),
    path("operations/accounts/new/", catalog.accounts, name="accounts"),
    path("operations/audit/", catalog.audit_log, name="audit"),
    path("operations/roles/<int:pk>/revoke/", catalog.revoke_role, name="role-revoke"),
    path("operations/<slug:section>/", catalog.catalog, {"technical": True}, name="technical-section"),
    path("operations/<slug:section>/new/", catalog.catalog, {"technical": True, "edit": True}, name="technical-create"),
    path("operations/<slug:section>/<int:pk>/", catalog.catalog, {"technical": True, "edit": True}, name="technical-edit"),
] + journal_patterns + rating_patterns + exam_patterns + learning_patterns + calendar_patterns + excel_patterns
