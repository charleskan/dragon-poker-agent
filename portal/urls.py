from django.urls import path

from . import accounts, imports, jobs, play_account, views, vmos_delivery

account = "api/games/<uuid:tid>"
urlpatterns = [
    path("", views.asset),
    path("healthz", views.health),
    path("assets/<str:name>", views.asset),
    path("api/session", accounts.state),
    path("api/activate", accounts.redeem),
    path("api/login", accounts.sign_in),
    path("api/logout", accounts.sign_out),
    path("api/password", accounts.change_password),
    path("api/admin", accounts.admin_data),
    path("api/admin/google-play", play_account.info),
    path("api/admin/google-play/open", play_account.configure),
    path("api/admin/users", accounts.save_user),
    path("api/admin/games", views.save_game),
    path("api/admin/devices", imports.devices),
    path("api/games", views.games),
    path(account, views.detail),
    path(account + "/progress", views.progress),
    path(account + "/recoveries", views.recoveries),
    path(account + "/settings", views.save_choices),
    path(account + "/manual", views.manual),
    path(account + "/enrol", imports.enrol),
    path(account + "/reserve", imports.reserve),
    path(account + "/ready", jobs.ready),
    path(account + "/role", vmos_delivery.role),
    path(account + "/role/confirm", vmos_delivery.confirm_role),
    path(account + "/transfer", vmos_delivery.challenge),
    path(account + "/transfer/submit", vmos_delivery.submit),
    path(account + "/open-store", jobs.open_store),
    path(account + "/resume-play", jobs.resume_play),
    path(account + "/import", imports.upload),
    path(account + "/launch", jobs.launch),
    path(account + "/cancel", jobs.cancel),
]
