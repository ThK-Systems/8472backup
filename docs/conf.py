import guzzle_sphinx_theme

project = "8472backup"

extensions = ["sphinxcontrib.jquery"]
templates_path = ["_templates"]

html_theme = "guzzle_sphinx_theme"
html_theme_path = guzzle_sphinx_theme.html_theme_path()
html_logo = "../resources/8472backup-logo-1024x273.webp"
html_sidebars = {"**": ["logo-text.html", "globaltoc.html", "searchbox.html"]}
