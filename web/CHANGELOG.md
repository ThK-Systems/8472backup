### [30.12.2026]
- Release `1.0.0-beta8.3`
- Shorten five homepage sections by removing repeated explanations.
- Release `1.0.0-beta8.2`
- Use `ThK-Systems / Thomas Kuhlmann and Partners` for the website copyright attribution.
- Name ThK-Systems as the planned commercial support provider and link to its website.
- Release `1.0.0-beta8.1`
- Explain when browsing a snapshot holds the repository lock and how to release it.

### [29.12.2026]
- Release `1.0.0-beta.8`
- Release `1.0.0-beta.7`
- List the supported CPU architectures for both client and server packages.
- Release `0.3.8`
- Restore the installation paragraph spacing and lower the illustration slightly.
- Add a WebP illustration alongside the installation text from the second paragraph.
- Remove the distribution logo row from the installation section.
- Add 24 pixels of extra spacing between the Debian and Ubuntu installation logos.
- Widen the Debian logo and narrow the other three installation logos by another 15%.
- Refine the relative widths of the four installation logos.
- Balance the four installation logos at a common visible height of about 66 pixels on wide screens.
- Add Ubuntu and Fedora installation logos and replace the Red Hat logo with a transparent SVG.
- Place the Debian and Red Hat logos in Installation and remove the Ansible logo.
- Place the Ansible Community logo between the Ansible Integration paragraphs.
- Add an Ansible Integration chapter and feature it in the hero banner.
- Release `0.3.7`
- Place the Community Support illustration before the closing paragraph.
- Split Community Support and planned Commercial Support, with separate illustrations and navigation links.
- Add 100% FOSS forever to the hero feature line.
- Release `0.3.6`

### [28.12.2026]
- Document the default backup-set directory for root in the Quick Start.

### [27.12.2026]
- Release `0.3.5`
- Add Multi-User to the hero feature line before the license.
- Release `0.3.4`
- Clarify that the Debian and Fedora server packages set up the service account and start the systemd service.
- Name the dedicated `_8472backup` server account in the installation section.

### [23.12.2026]
- Release `0.3.3`
- Highlight the two post-quantum encryption paragraphs in the same style as the restore example.
- Describe AES-256-GCM as the post-quantum symmetric protection for backup data.
- Add PQC to the hero and explain hybrid SSH and the NTS fallback under Encryption and retention.
- Release `0.3.2`
- Remove the redundant divider below the ransomware origin story.
- Convert the ransomware animation from GIF to lossless animated WebP.
- Double the fade-in time for the ransomware symbol and caption, with more frames for smoother motion.
- Release `0.3.1`
- Add a Christmas Nativity illustration beside the Beta badge with a Christmas greeting.

### [20.12.2026]
- Release `0.3.0`
- Add Copy buttons to Quick Start commands and show both ways to unmount after the restore test.
- Show the read-only mount command in the Quick Start restore test.
- Set Borg Collective in the Contributions acknowledgement in the original Borg green and a slightly heavier weight.
- Add a first-restore check to Quick Start and links to Releases and Source under Project status.
- Spell out Ransomware Protection in the header navigation.
- Add Installation before Quick Start in the hero and remove the duplicate Quick Start link from the top bar.
- Show the Beta badge in the header and make Quick Start the primary hero link.
- Link Documentation with the Read the Docs logo before GitHub, remove The Project menus, and place License after Project status.
- Let Neva lift her wings on hover or tap and hold them up for 3.5 seconds, with support for reduced motion.
- Slow down the caption fade-in beside the ransomware screen.
- Fade in the ransomware prohibition symbol and its caption together once, with a static reduced-motion version.
- Trim the visible white space and reduce the top margin of the support illustration.
- Tighten the framing and spacing around the encryption diagram, especially above it.
- Move the encryption diagram above the optional size-padding note.
- Enlarge and raise the message next to the ransomware screen.
- Widen the ransomware screen and add a short message beside it.
- Add a compact ransomware screen with a translucent prohibition symbol above the protection explanation.

### [17.12.2026]
- Release `0.2.3`
- Add spacing before the recovery guide link.
- Open the recently added documentation links in a new tab and mark them with the standard external-link arrow.
- Release `0.2.2`
- Link the Ansible integration guide and keep the Ansible Vault recommendation in Disaster Recovery.
- Release `0.2.1`
- Remove the development-version notice from the Quick Start.

### [16.12.2026]
- List Fedora 45 alongside Debian Forky as a target platform for the client and server.
- Release `0.2.0`
- Update the website project status from alpha to beta.

### [15.12.2026]
- Clarify that snapshot protection covers pruning, direct deletion, and retirement cleanup, and that reinitialization cannot reset it.
- Release `0.1.7`
- Add a Disaster Recovery section on saving the client state and passphrase, Ansible, and the recovery guide.
- Thank Thomas Waldmann and the Borg Collective for the inspiration from BorgBackup 2.

### [14.12.2026]
- Describe recovering files and directories by their relative mount paths.
- Describe dated snapshot directories, relative source paths and the `--absolute-path` mount option.
- Release `0.1.6`
- Show push mode first and use a parenthetical planned label for pull mode.
- Mark pull mode as planned and describe push as the available backup mode.

### [12.12.2026]
- Describe the SSH host key confirmation in the Quick Start.
- Document Bash and Zsh tab completion in the client packages.
- Explain the Debian server package's first-install storage directory prompt.
- Remove the link to the retired Alpha 1 Quick Start section.
- Align the Quick Start with release-specific instructions, document the pruning preview, and link to the installation and recovery guides on Read the Docs.
- Document Fedora RPM packages alongside Debian packages in the installation section.
- Use `docs/index.rst` as the website text reference and move illustration prompts into `builder/image-prompts/`.
- Move the local website to `web/`, with content, build files and deployment samples in separate directories.

### [11.12.2026]
- Release `0.1.5`
- Add a two-step Quick Start for client initialization and a push backup of the Documents directory after server installation, and link it from the site navigation. Label the section FIRST BACKUP. Link the word documentation to Read the Docs. Document the default path to the backup-set configuration.
- Release `0.1.4`
- Add a compass emoji to the Overview link in both headers.
- Mark external links on both pages with a black text arrow at the same font size as the link text.
- Attribute the dedication to Thomas and match its wording to the project README.
- Serve the seven illustrations and diagrams in the main content as smaller WebP files.
- Release `0.1.3`
- Apply the site palette to the topology, encryption and retention, and ransomware protection diagrams.
- Document umount as an alternative for unmounting snapshots.
- Expand the engineering background and link the German imprint and privacy policy in the footer.
- Add engineering experience, a personal project note, and the quality assurance practices from the README.
- Release `0.1.2`
- Add a chain emoji to the Protection link in the header.
- Explain how commissioned extensions fit into the project and are released to all users at the same time.
- Show three equally sized, staggered speech bubbles in the Support illustration, including one with a headset, and reduce its display size.
- Direct contribution proposals to GitHub Discussions and illustrate the Support section.
- Expand the Contributions and Support sections and link the GitHub contribution guide.
- Add Contributions and Support sections and the project dedication with a small portrait of Neva.
- Release `0.1.1`
- Align the mobile hamburger button with the top of the logo and work-in-progress badge.
- Restore the local development website on localhost port 80.
- Use IPv4 only for the HTTPS vHost and inherit centrally configured TLS hardening.
- Add an HTTPS-only nginx reverse proxy configuration and use deployment port 8210.
- Add docker-compose.yml to run the published registry image behind a host reverse proxy.
- Release `0.1`
- Add a font-sized GitHub logo before the header repository link.
- Highlight deduplication, compression and optional size obfuscation as features.
- Add Very easy to install with Debian package and setup details.
- Emphasize read-only snapshot mounting and add a mount/unmount example.
- Add a grayscale illustration to Encryption and retention.
- Add a green open-source illustration and rename the section to Free and open source.
- Reduce the ransomware protection diagram display size by 20 percent.
- State that 8472backup will always remain fully FOSS, without freemium, open core or paid feature tiers.
- Open external website links in a new tab.
- Add source-checked project website content about storage, encryption, protection, Linux and open source.
- Link Documentation to Read the Docs, add a Source link to GitHub, and add a mobile hamburger menu.
- Add a construction-style Work in progress badge next to the header logo.
- Add a standalone static website based on the 8472backup documentation.
- Add Docker/nginx hosting and a reverse proxy configuration example.
