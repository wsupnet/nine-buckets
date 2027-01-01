"""The app's version and its release notes, newest first.

To ship a release, add an entry at the top: its version becomes the running one,
and anyone updating from an older version is shown it once (see settings.unseen).
Keep each line short and in plain language; it is read by the person using the app.
"""

RELEASES = [
    {
        "version": "1.2.0",
        "date": "2027-01-01",
        "title": "Settings",
        "changes": [
            "New Settings page for your preferences, passphrase and backups.",
            "Change your passphrase in the app. Your other devices are signed out.",
            "Choose a top menu bar or a side menu bar. Small screens get a compact menu.",
            "Choose a light or dark theme, or match your device.",
            "Choose which page opens first.",
            "Set how often prices refresh and backups run, and how long backups are kept.",
            "Backups & export moved from History to Settings.",
            "What's new: release notes appear once after an update, and stay in Settings.",
        ],
    },
    {
        "version": "1.1.0",
        "date": "2026-11-17",
        "title": "Business balance sheets",
        "changes": [
            "Give a business its own balance sheet, and count your share of it.",
            "Simpler setup: one data folder, and a passphrase generated on first start.",
            "Security fixes and updated dependencies.",
        ],
    },
    {
        "version": "1.0.0",
        "date": "2026-10-22",
        "title": "First release",
        "changes": [
            "Net worth, nine buckets with targets, automatic prices, cost basis,"
            " history and backups.",
        ],
    },
]

VERSION = RELEASES[0]["version"]


def parse(version):
    """"1.10.0" -> (1, 10, 0), so versions compare as numbers; () if unreadable."""
    try:
        return tuple(int(part) for part in version.split("."))
    except (AttributeError, ValueError):
        return ()
