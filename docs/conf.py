from importlib.resources import files


project = "8472backup"
copyright = "2026-2027 by Thomas Kuhlmann & Partners"

extensions = ["sphinxcontrib.jquery"]
templates_path = ["_templates"]

html_theme = "guzzle_sphinx_theme"
html_theme_path = [str(files(html_theme))]
html_logo = "../resources/8472backup-logo-1024x273.webp"
html_favicon = "../web/content/assets/favicon.svg"
html_sidebars = {
    "**": [
        "logo-text.html",
        "readthedocs-versions.html",
        "searchbox.html",
        "readthedocs-downloads.html",
        "globaltoc.html",
    ],
}
html_static_path = ["_static"]
html_css_files = ["8472backup.css"]
html_js_files = [("readthedocs-sidebar.js", {"defer": "defer"})]

latex_appendices = ["license", "ownership"]
