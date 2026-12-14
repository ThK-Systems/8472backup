const documentationVersion = document.getElementById("documentation-version");
const documentationVersions = document.getElementById("documentation-versions");
const documentationDownloads = document.getElementById("documentation-downloads");
const documentationDownloadLinks = document.getElementById("documentation-download-links");

const commandArguments = document.querySelector('.sidebar-toc a[href="#command-line-arguments"]');
const commandArgumentLinks = commandArguments?.nextElementSibling;
if (commandArgumentLinks?.localName === "ul") {
  const disclosure = document.createElement("details");
  const label = document.createElement("summary");
  label.textContent = commandArguments.textContent;
  commandArguments.replaceWith(disclosure);
  disclosure.append(label, commandArgumentLinks);
}

function updateDocumentationSidebar(data) {
  const current = data.versions.current;
  const versions = data.versions.active.filter((version) => version.built);
  if (!versions.some((version) => version.slug === current.slug)) {
    versions.unshift(current);
  }

  documentationVersion.replaceChildren(...versions.map((version) => (
    new Option(version.slug, version.urls.documentation, false, version.slug === current.slug)
  )));
  documentationVersions.hidden = false;

  const links = [];
  for (const [format, label] of [["pdf", "PDF"], ["htmlzip", "HTML"]]) {
    const url = current.downloads?.[format];
    if (!url) continue;

    const link = document.createElement("a");
    link.href = url;
    link.textContent = label;
    if (links.length) links.push(" | ");
    links.push(link);
  }
  documentationDownloadLinks.replaceChildren(...links);
  documentationDownloads.hidden = links.length === 0;
}

documentationVersion.addEventListener("change", () => {
  window.location.assign(documentationVersion.value);
});

document.addEventListener("readthedocs-addons-data-ready", (event) => {
  updateDocumentationSidebar(event.detail.data());
});

if (window.ReadTheDocsEventData) {
  updateDocumentationSidebar(window.ReadTheDocsEventData.data());
}
