%global collection_namespace %{_datadir}/ansible/collections/ansible_collections/thksystems
%global collection_dir %{collection_namespace}/p8472backup
%global _python_bytecompile_extra 0

Name:           8472backup-ansible
Version:        1.0.1
Release:        1%{?dist}
Summary:        Ansible collection for configuring 8472backup clients
License:        AGPL-3.0-only
URL:            https://8472backup.readthedocs.io/en/latest/integrations/ansible.html
Source0:        thksystems-p8472backup-%{version}.tar.gz
BuildArch:      noarch
BuildRequires:  gzip
BuildRequires:  tar
Requires:       ansible-core >= 2.20.0

%description
The 8472backup Ansible collection runs on the controller. Use it to register
clients and backup sets and save recovery state in Ansible Vault.

%prep
%autosetup -c

%build
# The Galaxy archive already contains the files and manifests to install.

%install
install -d %{buildroot}%{collection_dir}
cp -a FILES.json MANIFEST.json LICENSE README.md examples meta plugins %{buildroot}%{collection_dir}/

%files
%doc README.md
%dir %{collection_namespace}
%dir %{collection_dir}
%license %{collection_dir}/LICENSE
%{collection_dir}/FILES.json
%{collection_dir}/MANIFEST.json
%{collection_dir}/README.md
%{collection_dir}/examples/
%{collection_dir}/meta/
%{collection_dir}/plugins/

%changelog
* Thu Dec 17 2026 Thomas Kuhlmann <mail@thomas-kuhlmann.de> - 1.0.0-1
- Initial RPM packaging for the 8472backup Ansible collection.
