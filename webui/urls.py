from django.urls import path

from . import views

app_name = "webui"

urlpatterns = [
    path(
        "home/",
        views.placeholder,
        {
            "nav_key": "home",
            "title": "Home",
            "lane_note": "The salon home screen arrives with a later lane.",
        },
        name="home",
    ),
    path("", views.day_book, name="daybook"),
    path("daybook/fragment/", views.day_book_fragment, name="daybook_fragment"),
    path("daybook/move/", views.day_book_move, name="daybook_move"),
    path("daybook/status/", views.day_book_status, name="daybook_status"),
    path("daybook/book/", views.day_book_book, name="daybook_book"),
    path("daybook/book/options/", views.day_book_book_options, name="daybook_book_options"),
    path("daybook/clients/search/", views.day_book_client_search, name="daybook_client_search"),
    path("daybook/pack/", views.day_book_pack, name="daybook_pack"),
    path("daybook/apply/", views.day_book_apply, name="daybook_apply"),
    path("daybook/price/", views.day_book_price, name="daybook_price"),
    path("daybook/break/", views.day_book_break, name="daybook_break"),
    path(
        "daybook/break/remove/",
        views.day_book_break_remove,
        name="daybook_break_remove",
    ),
    path("daybook/checkout/", views.day_book_checkout, name="daybook_checkout"),
    path("clock/status/", views.clock_status, name="clock_status"),
    path("signin/", views.sign_in, name="sign_in"),
    path("signin/pin/", views.sign_in_pin, name="sign_in_pin"),
    path("signout/", views.sign_out, name="sign_out"),
    path("my-day/", views.my_day, name="my_day"),
    path("clock/toggle/", views.clock_toggle, name="clock_toggle"),
    path("daybook/receipt-email/", views.day_book_receipt_email, name="daybook_receipt_email"),
    path("daybook/products/", views.day_book_products, name="daybook_products"),
    path("daybook/note/", views.day_book_note, name="daybook_note"),
    path("price-book/", views.price_book, name="pricebook"),
    path("clients/", views.clients, name="clients"),
    path("team/", views.team, name="team"),
    path("roster/", views.roster_book, name="roster"),
    path("roster/apply/", views.roster_apply, name="roster_apply"),
    path("products/", views.products_page, name="products"),
    path("insights/", views.insights_page, name="insights"),
    path(
        "insights/export/<str:kind>/",
        views.insights_export,
        name="insights_export",
    ),
    path("pos/", views.pos, name="pos"),
    path("automations/", views.automations_page, name="automations"),
    path(
        "automations/send/",
        views.automations_send,
        name="automations_send",
    ),
    path("settings/", views.settings_page, name="settings"),
    path("settings/save/", views.settings_save, name="settings_save"),
    path("book/", views.book_page, name="book"),
    path("book/availability/", views.book_availability, name="book_availability"),
    path("book/confirm/", views.book_confirm, name="book_confirm"),
    path("book/done/", views.book_done, name="book_done"),
]
