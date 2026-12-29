%{!?release_version:%global release_version 0.0.0}
%{!?release_tag:%global release_tag v0.0.0}
%global debug_package %{nil}
# The launchers import private modules from their own directories.
%undefine _py3_shebang_P
%global clientdir %{_libdir}/8472backup-client
%global serverdir %{_libdir}/8472backup-server
%global blake3_version 1.0.12

Name:           8472backup
Version:        %{release_version}
Release:        1%{?dist}
Summary:        Encrypted deduplicating backup
License:        AGPL-3.0-only AND Apache-2.0
URL:            https://8472backup.readthedocs.io/en/%{release_tag}/
Source0:        https://github.com/ThK-Systems/8472backup/releases/download/%{release_tag}/%{name}-%{version}.tar.gz
# Fedora 45 does not package the Python BLAKE3 binding.
Source1:        https://files.pythonhosted.org/packages/3d/0a/9a90b16517890b7e16de25ad51bc9ce956d1ec288fed5975f9822845dfb4/blake3-%{blake3_version}.tar.gz
Source2:        blake3-%{blake3_version}-cargo-vendor.tar.gz
BuildRequires:  gcc
BuildRequires:  cargo
BuildRequires:  maturin
BuildRequires:  pyproject-rpm-macros
BuildRequires:  python3-devel >= 3.14
BuildRequires:  python3dist(cython) >= 3.2
BuildRequires:  python3dist(cryptography) >= 49.0.0
BuildRequires:  python3dist(installer)
BuildRequires:  python3dist(pip)
BuildRequires:  python3dist(setuptools) >= 82.0.1
BuildRequires:  python3dist(setuptools-scm) >= 9.2.2
BuildRequires:  systemd-rpm-macros
BuildRequires:  util-linux

%description
8472backup provides client-side encrypted backups with deduplication
and server-enforced snapshot retention.

%package server
Summary:        Encrypted backup repository server
Requires:       python(abi) = %{python3_version}
Requires:       python3 >= 3.14
Requires:       python3dist(cryptography) >= 49.0.0
Requires:       python3dist(pyopenssl)
Requires:       python3dist(prometheus-client)
Requires:       ca-certificates
Requires:       openssh-clients >= 10.6
Requires:       tzdata
Requires:       bash
Requires(pre):  /usr/bin/systemd-sysusers
Requires(pre):  shadow-utils
Recommends:     openssh-server >= 10.6
Provides:       user(_8472backup)
%{?systemd_requires}

%description server
Store client-encrypted backups and enforce snapshot retention.
Includes the daemon, local administration command, and SSH connector.

%package client
Summary:        Encrypted backup and recovery client
License:        AGPL-3.0-only AND Apache-2.0 AND MIT AND Unicode-3.0 AND (Apache-2.0 WITH LLVM-exception)
Requires:       python(abi) = %{python3_version}
Provides:       bundled(python3dist(blake3)) = %{blake3_version}
Requires:       python3dist(cryptography) >= 49.0.0
Requires:       python3dist(lz4)
Requires:       openssh-clients >= 10.6
Recommends:     fuse3
Recommends:     python3dist(pyfuse3)

%description client
Back up files to an 8472backup server using content-defined chunking,
deduplication and client-side encryption. Inspect, verify and recover snapshots.

%prep
%autosetup
tar -xzf %{SOURCE1}
tar -xzf %{SOURCE2} -C blake3-%{blake3_version}
cat blake3-%{blake3_version}/vendor-config.toml >> blake3-%{blake3_version}/.cargo/config.toml

%build
export SETUPTOOLS_SCM_PRETEND_VERSION_FOR_8472BACKUP=$(printf '%%s' '%{version}' | tr '~' '-')
%pyproject_wheel
pushd blake3-%{blake3_version}
maturin build --offline --locked --release --compatibility linux --interpreter %{python3} --out ../blake3-wheel
popd

%install
%pyproject_install
%{python3} -m installer --destdir %{buildroot} --prefix %{_prefix} blake3-wheel/*.whl
sitearch=%{buildroot}%{python3_sitearch}
client=%{buildroot}%{clientdir}
server=%{buildroot}%{serverdir}
find "$sitearch/p8472backup" -type f -name '*.pyc' -delete
install -d "$client/p8472backup" "$server/p8472backup/archive"
cp -a "$sitearch"/8472backup-*.dist-info "$client/"
mv "$sitearch"/8472backup-*.dist-info "$server/"
rm -f "$client"/*.dist-info/RECORD "$server"/*.dist-info/RECORD
rm -rf "$client"/*.dist-info/licenses "$server"/*.dist-info/licenses
for item in __init__.py common protocol; do
    cp -a "$sitearch/p8472backup/$item" "$client/p8472backup/"
    mv "$sitearch/p8472backup/$item" "$server/p8472backup/"
done
cp -a "$sitearch/p8472backup/archive/"{__init__,objects}.py "$server/p8472backup/archive/"
mv "$sitearch/p8472backup/"{archive,client} "$client/p8472backup/"
mv "$sitearch/p8472backup/"{connector,server,storage} "$server/p8472backup/"
mv "$sitearch"/blake3 "$sitearch"/blake3-*.dist-info "$client/"

install -d blake3-licenses/blake3-python
mv "$client"/blake3-*.dist-info/licenses/LICENSE blake3-licenses/blake3-python/
for crate in blake3-%{blake3_version}/vendor/*; do
    for license in "$crate"/LICENSE* "$crate"/COPYING*; do
        if [ -f "$license" ]; then
            install -D -m 0644 "$license" "blake3-licenses/${crate##*/}/${license##*/}"
        fi
    done
done
install -d %{buildroot}%{_licensedir}/8472backup-client
mv blake3-licenses %{buildroot}%{_licensedir}/8472backup-client/
hardlink --content %{buildroot}%{_licensedir}/8472backup-client/blake3-licenses
find "$client" "$server" -type f -name '*.so' -exec strip --strip-unneeded {} +

mv %{buildroot}%{_bindir}/8472backup "$client/"
ln -sr "$client/8472backup" %{buildroot}%{_bindir}/8472backup
for command in 8472backupd 8472backup-admin 8472backup-connector; do
    mv "%{buildroot}%{_bindir}/$command" "$server/"
    ln -sr "$server/$command" "%{buildroot}%{_bindir}/$command"
done
install -D -m 0600 samples/server-config/server-config.toml %{buildroot}%{_sysconfdir}/8472backup/server.toml
install -D -m 0644 samples/systemd/8472backupd.service %{buildroot}%{_unitdir}/8472backupd.service
sed -i 's|PYTHONPATH=/usr/lib/8472backup-server |PYTHONPATH=%{serverdir} |' %{buildroot}%{_unitdir}/8472backupd.service
install -D -m 0644 packaging/8472backup.sysusers %{buildroot}%{_sysusersdir}/8472backup.conf
install -D -t %{buildroot}%{_docdir}/8472backup-client/examples -m 0644 \
    samples/client-config/*.toml samples/client-config/samples.exclude
install -D -t %{buildroot}%{_docdir}/8472backup-server/examples -m 0644 \
    samples/server-config/server-config.toml samples/systemd/8472backupd.service.d/10-strict.conf
install -D -m 0644 packaging/man/8472backup.1 %{buildroot}%{_mandir}/man1/8472backup.1
install -D -t %{buildroot}%{_mandir}/man8 -m 0644 packaging/man/*.8
install -D -m 0644 packaging/completions/8472backup %{buildroot}%{_datadir}/bash-completion/completions/8472backup
install -D -m 0644 packaging/completions/_8472backup %{buildroot}%{_datadir}/zsh/site-functions/_8472backup
sed -i 's/@DOC_VERSION@/%{release_tag}/g' %{buildroot}%{_mandir}/man{1,8}/8472backup*.[18]
sed -i 's|https://8472backup\.readthedocs\.io/en/latest/|%{url}|g' README.md

%check
export PYTHONDONTWRITEBYTECODE=1
expected=$(%{python3} -c 'from packaging.version import Version; print(Version("%{version}".replace("~", "-")))')
test "$(%{buildroot}%{clientdir}/8472backup --version)" = "$expected"
test "$(%{buildroot}%{serverdir}/8472backupd --version)" = "$expected"
PYTHONPATH=%{buildroot}%{clientdir} %{python3} -c 'from p8472backup.archive import _metadata; from p8472backup.client import _attributes, _offsets; from blake3 import blake3; assert len(blake3(key=bytes(32)).digest()) == 32'
PYTHONPATH=%{buildroot}%{serverdir} %{python3} -sP -c 'from p8472backup.storage.file import _index'

%pre server
if ! getent passwd _8472backup >/dev/null; then
    # Use an invalid password value that permits public-key authentication without PAM.
    useradd --system --gid _8472backup --home-dir /var/lib/8472backup-server --no-create-home \
        --comment '8472backup server' --shell /bin/bash --password '*' _8472backup || exit 1
fi

%post server
service_user=_8472backup
service_home=/var/lib/8472backup-server
if [ "$(id -u "$service_user")" -eq 0 ] || [ "$(id -gn "$service_user")" != "$service_user" ] ||
    [ "$(getent passwd "$service_user" | cut -d: -f6-7)" != "$service_home:/bin/bash" ]; then
    echo "The $service_user account must be unprivileged and use group $service_user, home $service_home, and shell /bin/bash" >&2
    exit 1
fi
for directory in "$service_home" "$service_home/.ssh"; do
    if [ ! -e "$directory" ] && [ ! -L "$directory" ]; then
        mkdir -m 0700 -- "$directory" || exit 1
        chown -h "$service_user:$service_user" -- "$directory" || exit 1
    fi
    if [ ! -d "$directory" ] || [ "$(stat -c '%%U:%%G %%a' -- "$directory")" != "$service_user:$service_user 700" ]; then
        echo "$directory must be owned by $service_user:$service_user with mode 0700" >&2
        exit 1
    fi
done
if [ ! -d /srv/8472backup ]; then
    install -d -o "$service_user" -g "$service_user" -m 0700 /srv/8472backup || exit 1
fi
if [ -f %{_sysconfdir}/8472backup/server.toml ] && [ ! -L %{_sysconfdir}/8472backup/server.toml ]; then
    chmod 0600 %{_sysconfdir}/8472backup/server.toml || exit 1
    chown "$service_user:$service_user" %{_sysconfdir}/8472backup/server.toml || exit 1
fi
%systemd_post 8472backupd.service
if [ "$1" -eq 1 ] && [ -d /run/systemd/system ]; then
    systemctl enable --now 8472backupd.service
fi

%preun server
%systemd_preun 8472backupd.service

%postun server
%systemd_postun_with_restart 8472backupd.service

%files server
%license LICENSE src/p8472backup/server/trusted_time/LICENSE.nts
%doc README.md SECURITY.md CHANGELOG.md
%doc %{_docdir}/8472backup-server/examples
%attr(0755,root,root) %dir %{_sysconfdir}/8472backup
%attr(-,_8472backup,_8472backup) %config(noreplace) %{_sysconfdir}/8472backup/server.toml
%{_unitdir}/8472backupd.service
%{_sysusersdir}/8472backup.conf
%{serverdir}
%{_bindir}/8472backup-admin
%{_bindir}/8472backup-connector
%{_bindir}/8472backupd
%{_mandir}/man8/8472backup*.8*

%files client
%license LICENSE
%license %{_licensedir}/8472backup-client/blake3-licenses
%doc README.md SECURITY.md CHANGELOG.md
%doc %{_docdir}/8472backup-client/examples
%attr(0755,root,root) %dir %{_sysconfdir}/8472backup
%{clientdir}
%{_bindir}/8472backup
%{_mandir}/man1/8472backup.1*
%{_datadir}/bash-completion/completions/8472backup
%{_datadir}/zsh/site-functions/_8472backup

%changelog
* Thu Dec 10 2026 Thomas Kuhlmann <mail@thomas-kuhlmann.de> - %{version}-%{release}
- Initial RPM packaging.
