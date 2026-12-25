app_name = "toku_erpnext"
app_title = "Toku for ERPNext"
app_publisher = "Toku"
app_description = "Import approved Toku contractor invoices into ERPNext as draft Purchase Invoices."
app_email = "support@toku.com"
app_license = "mit"
required_apps = ["erpnext"]

app_icon_url = "/assets/toku_erpnext/images/toku-icon.svg"

add_to_apps_screen = [
    {
        "name": "toku_erpnext",
        "logo": "/assets/toku_erpnext/images/toku-icon.svg",
        "title": "Toku",
        "route": "/app/toku-settings",
        "has_permission": "toku_erpnext.api.has_app_permission",
    }
]

# Keep sync log records when an accountant deletes a draft Purchase Invoice so
# deleted drafts remain tracked and are not recreated on the next sync.
ignore_links_on_delete = ["Toku Invoice Sync Log"]

scheduler_events = {
    "hourly_long": [
        "toku_erpnext.sync.scheduled_hourly_sync",
    ],
    "daily_long": [
        "toku_erpnext.sync.scheduled_daily_sync",
    ],
}
