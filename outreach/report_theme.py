"""The Sightline look (sightaud.com), shared by the weekly report email and its PDF.

Taken from the site's own stylesheet and logo: an Apple-style system design with near-black ink, light grey
surfaces, one bright blue accent and soft red, amber and green tints for status. System fonts only, so nothing is
downloaded when the email is opened (fewer spam signals, and the same look in every mail app).
"""
THEME = {
    'ink': '#1d1d1f', 'ink2': '#2c2c2e', 'black': '#000000', 'track': '#3a3a3c',
    'muted': '#6e6e73', 'faint': '#aeaeb2', 'line': '#e5e5ea', 'surface': '#f5f5f7',
    'blue': '#2997ff', 'blue_btn': '#0071e3',
    'good': '#1f7a3a', 'good_solid': '#1f8f3f', 'good_bg': '#e8f5ec',
    'warn': '#9a5b00', 'warn_solid': '#b25e00', 'warn_bg': '#fff3df',
    'bad': '#b3261e', 'bad_solid': '#b3261e', 'bad_bg': '#fde9e7',
    'font': "-apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif",
    'mono': "ui-monospace, SFMono-Regular, Menlo, Consolas, monospace",
}

# status -> (text colour, tint background, solid colour)
STATUS_COLORS = {
    'pass': (THEME['good'], THEME['good_bg'], THEME['good_solid']),
    'warn': (THEME['warn'], THEME['warn_bg'], THEME['warn_solid']),
    'fail': (THEME['bad'], THEME['bad_bg'], THEME['bad_solid']),
}


def score_color(score):
    """The solid colour for a 0-100 score: green from 80, amber from 55, otherwise red."""
    return THEME['good_solid'] if score >= 80 else (THEME['warn_solid'] if score >= 55 else THEME['bad_solid'])
