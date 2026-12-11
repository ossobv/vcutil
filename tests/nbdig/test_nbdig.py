from contextlib import redirect_stderr, redirect_stdout
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from io import StringIO
from ipaddress import ip_address, ip_interface, ip_network
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, mock
import os
import warnings

BIN_DIR = Path(__file__).parent / '..' / '..'
API_URL = 'https://netbox.invalid/api'


def load_script_as_module(path, module_name=None):
    if module_name is None:
        module_name = Path(path).name
    loader = SourceFileLoader(module_name, str(path))
    spec = spec_from_loader(module_name, loader)
    mod = module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


nbdig = load_script_as_module(BIN_DIR / 'nbdig')


class FakeResponse(object):
    def __init__(self, data):
        self._data = data

    def json(self):
        return self._data


class FakeNetbox(object):
    """
    Stands in for the NetBox REST API: holds objects the way NetBox 4.x
    returns them and applies the (few) filters nbdig uses. Records the
    calls, so tests can check what was asked.
    """
    def __init__(self):
        self.devices = []
        self.vms = []
        self.interfaces = []        # dcim + virtualization interfaces
        self.ip_addresses = []
        self.mac_addresses = []
        self.prefixes = []
        self.calls = []
        self._next_id = 1

    def _id(self):
        self._next_id += 1
        return self._next_id

    # ------------------------------------------------------------------
    # Building the data
    # ------------------------------------------------------------------

    def add_host(self, name, kind='device', status='active', **extra):
        host = {
            'id': self._id(),
            'name': name,
            'status': {'value': status, 'label': status.title()},
            'primary_ip': None,
            'primary_ip4': None,
            'primary_ip6': None,
            'custom_fields': {},
        }
        if kind == 'device':
            host['oob_ip'] = None
            host['device_type'] = {'id': 1, 'slug': 'x11-generic'}
        host.update(extra)
        (self.devices if kind == 'device' else self.vms).append(host)
        return host

    def add_interface(self, host, name, mac=None, mgmt_only=False):
        kind = 'device' if host in self.devices else 'virtual_machine'
        iface = {
            'id': self._id(),
            'name': name,
            kind: {'id': host['id'], 'name': host['name']},
            'mgmt_only': mgmt_only,
            'primary_mac_address': None,
            '_kind': kind,
        }
        self.interfaces.append(iface)
        if mac is not None:
            self.add_mac(iface, mac)
        return iface

    def add_mac(self, iface, mac):
        object_type = (
            'dcim.interface' if iface['_kind'] == 'device'
            else 'virtualization.vminterface')
        rec = {
            'id': self._id(),
            'mac_address': mac.upper(),     # NetBox shows uppercase
            'assigned_object_type': object_type,
            'assigned_object_id': iface['id'],
            'assigned_object': self._brief_iface(iface),
        }
        self.mac_addresses.append(rec)
        if iface['primary_mac_address'] is None:
            iface['primary_mac_address'] = {
                'id': rec['id'], 'mac_address': rec['mac_address']}
        return rec

    def add_ip(self, address, iface=None, primary=False, oob=False,
               vrf=None, dns_name='', description='', status='active'):
        family = ip_interface(address).version
        rec = {
            'id': self._id(),
            'address': address,
            'family': {'value': family, 'label': f'IPv{family}'},
            'vrf': ({'id': 1, 'name': vrf, 'rd': vrf} if vrf else None),
            'status': {'value': status, 'label': status.title()},
            'dns_name': dns_name,
            'description': description,
            'assigned_object_type': None,
            'assigned_object_id': None,
            'assigned_object': None,
        }
        if iface is not None:
            rec['assigned_object_type'] = (
                'dcim.interface' if iface['_kind'] == 'device'
                else 'virtualization.vminterface')
            rec['assigned_object_id'] = iface['id']
            rec['assigned_object'] = self._brief_iface(iface)
            host = self._host_of(iface)
            brief = {'id': rec['id'], 'address': address, 'family': family}
            if primary:
                host[f'primary_ip{family}'] = brief
                # NetBox (PREFER_IPV4=False) prefers v6 for primary_ip.
                if family == 6 or host['primary_ip'] is None:
                    host['primary_ip'] = brief
            if oob:
                host['oob_ip'] = brief
        self.ip_addresses.append(rec)
        return rec

    def add_prefix(self, prefix, description=''):
        self.prefixes.append({
            'id': self._id(), 'prefix': prefix, 'description': description})

    def _brief_iface(self, iface):
        kind = iface['_kind']
        return {'id': iface['id'], 'name': iface['name'], kind: iface[kind]}

    def _host_of(self, iface):
        kind = iface['_kind']
        hosts = self.devices if kind == 'device' else self.vms
        return next(h for h in hosts if h['id'] == iface[kind]['id'])

    # ------------------------------------------------------------------
    # Answering
    # ------------------------------------------------------------------

    def get(self, url, params=None, **kwargs):
        assert url.startswith(API_URL), url
        path = url[len(API_URL):]
        params = list(params or ())
        self.calls.append((path, params))
        handler = {
            '/dcim/devices/': self._get_hosts,
            '/virtualization/virtual-machines/': self._get_hosts,
            '/dcim/interfaces/': self._get_interfaces,
            '/virtualization/interfaces/': self._get_interfaces,
            '/dcim/mac-addresses/': self._get_macs,
            '/ipam/ip-addresses/': self._get_ips,
            '/ipam/prefixes/': self._get_prefixes,
        }[path]
        results = handler(path, params)
        results = [
            {k: v for k, v in res.items() if not k.startswith('_')}
            for res in results]
        return FakeResponse({
            'count': len(results), 'next': None, 'previous': None,
            'results': results})

    def calls_to(self, path):
        return [params for pth, params in self.calls if pth == path]

    @staticmethod
    def _multi(params, key):
        return [v for k, v in params if k == key]

    @staticmethod
    def _value(field):
        if isinstance(field, dict):
            return field.get('value', field.get('slug', field.get('name')))
        return field

    def _match_common(self, rec, params, skip=()):
        for key, value in params:
            if key in ('limit', 'brief', 'exclude') or key in skip:
                continue
            value = str(value)
            if key == 'id':
                if str(rec['id']) not in map(
                        str, self._multi(params, 'id')):
                    return False
                continue
            if key.startswith('cf_'):
                field, lookup = key[3:], ''
                actual = rec['custom_fields'].get(field)
            else:
                field, _, lookup = key.partition('__')
                if field not in rec:
                    raise AssertionError(f'unknown filter {key!r}')
                actual = self._value(rec[field])
            actual = '' if actual is None else str(actual)
            if lookup == '' and actual.lower() != value.lower():
                return False
            if lookup == 'isw' and not actual.lower().startswith(
                    value.lower()):
                return False
            if lookup == 'ic' and value.lower() not in actual.lower():
                return False
            if lookup == 'ie' and value.lower() != actual.lower():
                return False
            if lookup == 'nie' and actual.lower() == value.lower():
                return False
        return True

    def _get_hosts(self, path, params):
        hosts = self.devices if path == '/dcim/devices/' else self.vms
        return [h for h in hosts if self._match_common(h, params)]

    def _get_interfaces(self, path, params):
        kind = 'device' if path.startswith('/dcim/') else 'virtual_machine'
        ifaces = [i for i in self.interfaces if i['_kind'] == kind]
        ids = [int(v) for v in self._multi(params, f'{kind}_id')]
        if ids:
            ifaces = [i for i in ifaces if i[kind]['id'] in ids]
        return [
            i for i in ifaces
            if self._match_common(i, params, skip=(f'{kind}_id',))]

    def _get_macs(self, path, params):
        macs = self.mac_addresses
        for key, kind in (
                ('device_id', 'device'),
                ('virtual_machine_id', 'virtual_machine')):
            ids = [int(v) for v in self._multi(params, key)]
            if ids:
                macs = [
                    m for m in macs if m['assigned_object'] and
                    kind in m['assigned_object'] and
                    m['assigned_object'][kind]['id'] in ids]
        for key in ('interface_id', 'vminterface_id'):
            ids = [int(v) for v in self._multi(params, key)]
            if ids:
                object_type = (
                    'dcim.interface' if key == 'interface_id'
                    else 'virtualization.vminterface')
                macs = [
                    m for m in macs
                    if m['assigned_object_type'] == object_type and
                    m['assigned_object_id'] in ids]
        return [
            m for m in macs if self._match_common(m, params, skip=(
                'interface_id', 'vminterface_id', 'device_id',
                'virtual_machine_id'))]

    def _get_ips(self, path, params):
        ips = self.ip_addresses
        for key, kind in (
                ('device_id', 'device'),
                ('virtual_machine_id', 'virtual_machine')):
            ids = [int(v) for v in self._multi(params, key)]
            if ids:
                ips = [
                    ip for ip in ips if ip['assigned_object'] and
                    kind in ip['assigned_object'] and
                    ip['assigned_object'][kind]['id'] in ids]
        for key, object_type in (
                ('interface_id', 'dcim.interface'),
                ('vminterface_id', 'virtualization.vminterface')):
            ids = [int(v) for v in self._multi(params, key)]
            if ids:
                ips = [
                    ip for ip in ips
                    if ip['assigned_object_type'] == object_type and
                    ip['assigned_object_id'] in ids]
        for key, value in params:
            if key == 'address':
                ips = [
                    ip for ip in ips
                    if ip_interface(ip['address']).ip == ip_address(value)]
            elif key == 'parent':
                net = ip_network(value)
                ips = [
                    ip for ip in ips
                    if ip_interface(ip['address']).version == net.version and
                    ip_interface(ip['address']).ip in net]
            elif key == 'family':
                ips = [
                    ip for ip in ips if ip['family']['value'] == int(value)]
        return ips

    def _get_prefixes(self, path, params):
        prefixes = self.prefixes
        for key, value in params:
            net = ip_network(value)
            if key == 'contains':
                prefixes = [
                    p for p in prefixes
                    if ip_network(p['prefix']).version == net.version and
                    net.subnet_of(ip_network(p['prefix']))]
            elif key == 'within':
                prefixes = [
                    p for p in prefixes
                    if ip_network(p['prefix']).version == net.version and
                    ip_network(p['prefix']) != net and
                    ip_network(p['prefix']).subnet_of(net)]
        return prefixes


def make_example_netbox():
    nb = FakeNetbox()

    walter = nb.add_host('walter.internal.lan', serial='W1')
    eth0 = nb.add_interface(walter, 'eth0', mac='00:25:90:aa:bb:01')
    nb.add_interface(walter, 'eth1', mac='00:25:90:aa:bb:02')
    bmc = nb.add_interface(
        walter, 'BMC', mac='3c:ec:ef:12:34:56', mgmt_only=True)
    nb.add_ip('10.32.1.5/24', eth0, primary=True)
    nb.add_ip('10.88.0.17/24', bmc, status='dhcp', oob=True)

    pve1 = nb.add_host('pve1', status='offline', serial='P1')
    eno1 = nb.add_interface(pve1, 'eno1', mac='ac:1f:6b:00:00:01')
    nb.add_interface(pve1, 'ipmi', mac='ac:1f:6b:00:00:99', mgmt_only=True)
    nb.add_ip('10.32.1.7/24', eno1, primary=True, dns_name='pve1.lan')

    vm = nb.add_host('walter.example.com', kind='virtual_machine')
    vmeth = nb.add_interface(vm, 'eth0', mac='52:54:00:00:00:01')
    nb.add_ip('123.123.123.123/24', vmeth, primary=True)
    nb.add_ip('2001:db8::5/64', vmeth, primary=True)

    nb.add_ip('10.32.1.99/24', dns_name='printer.lan', description='printer')

    nb.add_prefix('10.32.0.0/22', 'ROOT')
    nb.add_prefix('10.32.1.0/24', 'container /24')
    return nb


class NbdigTestCase(TestCase):
    def setUp(self):
        super().setUp()
        tmpdir = TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        self.tmpdir = Path(tmpdir.name)

        # Never read the user's real config.
        patcher = mock.patch.dict(os.environ)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ['XDG_CONFIG_HOME'] = str(self.tmpdir / 'xdg')
        for name, filename in (
                ('CONF_FILE', 'xdg/nbdig.ini'),
                ('NBTOOLS_CONF_FILE', 'home/.config/nbtools.ini')):
            patcher = mock.patch.object(
                nbdig, name, str(self.tmpdir / filename))
            patcher.start()
            self.addCleanup(patcher.stop)

        self.ini = self.write_ini('nbdig.ini', {'netbox.invalid': API_URL})

        self.fake = make_example_netbox()
        patcher = mock.patch.object(
            nbdig.ThinNetboxWrapper, '_get',
            side_effect=(lambda url, **kw: self.fake.get(url, **kw)))
        patcher.start()
        self.addCleanup(patcher.stop)

    def write_raw_ini(self, name, text):
        path = self.tmpdir / name
        with open(path, 'w') as fp:
            fp.write(text)
        return path

    def write_ini(self, name, sections):
        path = self.tmpdir / name
        with open(path, 'w') as fp:
            for section, api_url in sections.items():
                fp.write(
                    f'[{section}]\napi_url = {api_url}\n'
                    f'api_token = token-{section}\n\n')
        return path

    def nbdig(self, *args, config=True):
        "Run nbdig main(), return (exitcode, stdout, stderr)."
        argv = ['nbdig']
        if config:
            argv.extend(['-c', str(self.ini)])
        argv.extend(args)
        out, err = StringIO(), StringIO()
        code = 0
        with mock.patch('sys.argv', argv), \
                redirect_stdout(out), redirect_stderr(err), \
                mock.patch.object(nbdig, 'stderr', err), \
                warnings.catch_warnings():
            warnings.simplefilter('always')
            try:
                nbdig.main()
            except SystemExit as e:
                code = e.code
        return code, out.getvalue(), err.getvalue()

    def assertOutput(self, args, expected, code=0):
        got_code, out, err = self.nbdig(*args)
        self.assertEqual((got_code, out), (code, expected), err)
        return err


class ForwardLookupTest(NbdigTestCase):
    def test_exact_match_prints_primary_ip(self):
        self.assertOutput(['walter.internal.lan'], '10.32.1.5\n')

    def test_prefix_match_lists_hosts(self):
        self.assertOutput(['walter'], (
            'walter.example.com              2001:db8::5\n'
            'walter.internal.lan             10.32.1.5\n'))

    def test_glob(self):
        self.assertOutput(['*.internal.*'], '10.32.1.5\n')

    def test_exact_match_with_filter_property_stays_short(self):
        self.assertOutput(
            ['-p', 'status=active', 'walter.internal.lan'], '10.32.1.5\n')
        code, out, err = self.nbdig(
            '-p', 'status=offline', 'walter.internal.lan')
        self.assertEqual((code, out, err), (0, '', 'not found\n'))

    def test_exact_match_with_show_property_lists(self):
        self.assertOutput(['-p', 'status', 'walter.internal.lan'], (
            'walter.internal.lan             10.32.1.5        '
            '{status=active}\n'))

    def test_property_filter_and_show(self):
        self.assertOutput(['-p', 'status=offline', '-p', 'serial', 'p'], (
            'pve1                            10.32.1.7        '
            '{status=offline serial=P1}\n'))

    def test_not_found(self):
        code, out, err = self.nbdig('nonexistent')
        self.assertEqual((code, out, err), (0, '', 'not found\n'))


class InterfaceLookupTest(NbdigTestCase):
    def test_iface_short(self):
        self.assertOutput(['-i', 'BMC', 'walter.internal.lan'], '10.88.0.17\n')

    def test_iface_prefix(self):
        self.assertOutput(['-i', 'eth', 'walter'], (
            '10.32.1.5\n'
            '2001:db8::5\n'
            '123.123.123.123\n'))

    def test_iface_is_not_a_substring_match(self):
        code, out, err = self.nbdig('-i', 'th0', 'walter.internal.lan')
        self.assertEqual((code, out, err), (0, '', ''))

    def test_iface_ignores_case(self):
        self.assertOutput(['-i', 'bmc', 'walter.internal.lan'], '10.88.0.17\n')
        self.assertOutput(['-i', 'ETH', 'walter.internal.lan'], '10.32.1.5\n')

    def test_iface_with_filter_property_stays_short(self):
        self.assertOutput(
            ['-i', 'eno', '-p', 'status=offline', 'p'], '10.32.1.7\n')

    def test_iface_with_show_property_lists(self):
        self.assertOutput(['-i', 'eth', '-p', 'status', 'walter'], (
            'walter.example.com              2001:db8::5 123.123.123.123  '
            '{status=active}\n'
            'walter.internal.lan             10.32.1.5        '
            '{status=active}\n'))

    def test_iface_with_show_property_verbose(self):
        self.assertOutput(['-v', '-i', 'eno', '-p', 'serial', 'pve1'], (
            'pve1                           [10.32.1.7]       '
            'eno1             -                {serial=P1}\n'))

    def test_iface_verbose(self):
        self.assertOutput(['-v', '-i', 'eth', 'walter'], (
            'walter.example.com             [2001:db8::5]'
            '                             eth0             -\n'
            'walter.example.com              123.123.123.123  '
            'eth0             -\n'
            'walter.internal.lan            [10.32.1.5]       '
            'eth0             -\n'))


class ReverseLookupTest(NbdigTestCase):
    def test_ip(self):
        self.assertOutput(['-x', '10.32.1.5'], 'walter.internal.lan\n')

    def test_unassigned_ip(self):
        self.assertOutput(['-x', '10.32.1.99'], 'printer.lan\n')

    def test_net(self):
        self.assertOutput(['-x', '10.32.1.0/24'], (
            'printer.lan\n'
            'pve1\n'
            'walter.internal.lan\n'))

    def test_net_verbose(self):
        self.assertOutput(['-v', '-x', '10.32.1.0/24'], (
            'walter.internal.lan             10.32.1.5        '
            'eth0             -\n'
            'pve1                            10.32.1.7        '
            'eno1             -                "pve1.lan"\n'
            'printer.lan                     10.32.1.99       '
            '-                -                "printer"\n'))

    def test_with_property(self):
        self.assertOutput(['-x', '10.32.1.0/24', '-p', 'status'], (
            'walter.internal.lan             10.32.1.5        '
            '{status=active}\n'
            'pve1                            10.32.1.7        '
            '{status=offline}\n'
            # Unowned addresses have no properties to show.
            'printer.lan                     10.32.1.99\n'))

    def test_with_filter_property_stays_short(self):
        self.assertOutput(
            ['-x', '10.32.1.0/24', '-p', 'status=offline'], 'pve1\n')

    def test_tree(self):
        self.assertOutput(['-t', '-x', '10.32.1.0/24'], (
            '10.32.0.0/22                    ROOT\n'
            '  10.32.1.0/24                  container /24\n'))


class ConfigTest(NbdigTestCase):
    def test_default_config_location(self):
        (self.tmpdir / 'xdg').mkdir()
        self.write_ini('xdg/nbdig.ini', {'netbox.invalid': API_URL})
        code, out, err = self.nbdig('walter.internal.lan', config=False)
        self.assertEqual((code, out), (0, '10.32.1.5\n'), err)

    def test_unreadable_config(self):
        code, out, err = self.nbdig(
            '-c', str(self.tmpdir / 'missing.ini'), 'walter', config=False)
        self.assertEqual(code, 2)
        self.assertIn('cannot read', err)

    def test_several_contexts_need_choosing(self):
        self.ini = self.write_ini('two.ini', {
            'other': 'https://other.invalid/api', 'netbox.invalid': API_URL})
        code, out, err = self.nbdig('walter.internal.lan')
        self.assertEqual(code, 2)
        self.assertIn(
            'several contexts in ' + str(self.ini) + ', pick one with '
            '--context (or add a [default]): other, netbox.invalid', err)

    def test_context_picks_section(self):
        self.ini = self.write_ini('two.ini', {
            'other': 'https://other.invalid/api', 'netbox.invalid': API_URL})
        self.assertOutput(
            ['-C', 'netbox.invalid', 'walter.internal.lan'], '10.32.1.5\n')
        self.assertOutput(
            ['--context', 'netbox.invalid', 'walter.internal.lan'],
            '10.32.1.5\n')

    def test_unknown_context(self):
        code, out, err = self.nbdig('-C', 'nope', 'walter')
        self.assertEqual(code, 2)
        self.assertIn(
            "context 'nope' not found in " + str(self.ini) +
            ', choose from: netbox.invalid', err)

    def test_nbtools_config_fallback(self):
        (self.tmpdir / 'home/.config').mkdir(parents=True)
        self.write_ini(
            'home/.config/nbtools.ini', {'netbox.invalid': API_URL})
        code, out, err = self.nbdig('walter.internal.lan', config=False)
        self.assertEqual((code, out), (0, '10.32.1.5\n'), err)

    def test_nbdig_config_wins_over_nbtools_config(self):
        (self.tmpdir / 'home/.config').mkdir(parents=True)
        (self.tmpdir / 'xdg').mkdir()
        self.write_ini(
            'home/.config/nbtools.ini', {'nbtools': 'https://x.invalid/api'})
        self.write_ini('xdg/nbdig.ini', {'netbox.invalid': API_URL})
        code, out, err = self.nbdig('walter.internal.lan', config=False)
        self.assertEqual((code, out), (0, '10.32.1.5\n'), err)


class DefaultContextTest(NbdigTestCase):
    OTHER = (
        '[other]\n'
        'api_url = https://other.invalid/api\n'
        'api_token = other-token\n'
        '\n')
    NETBOX = (
        '[netbox.invalid]\n'
        f'api_url = {API_URL}\n'
        'api_token = token\n'
        '\n')

    def config(self, context=None):
        return nbdig.Config.from_ini(str(self.ini), context)

    def test_default_section_is_used(self):
        self.ini = self.write_raw_ini('d.ini', self.OTHER + (
            '[default]\n'
            f'api_url = {API_URL}\n'
            'api_token = token\n'))
        self.assertOutput(['walter.internal.lan'], '10.32.1.5\n')
        self.assertEqual(self.config().api_token, 'token')
        self.assertEqual(self.config(context='other').api_token, 'other-token')
        self.assertEqual(self.config(context='default').api_token, 'token')

    def test_uppercase_default_is_a_normal_context(self):
        # Not configparser's [DEFAULT]: its keys do not leak elsewhere.
        self.ini = self.write_raw_ini('d.ini', (
            '[DEFAULT]\n'
            f'api_url = {API_URL}\n'
            'api_token = token\n'
            '\n'
            '[other]\n'
            'api_url = https://other.invalid/api\n'))
        self.assertEqual(self.config().api_token, 'token')
        self.assertEqual(self.config(context='default').api_token, 'token')
        with self.assertRaisesRegex(
                nbdig.StartupError, r'api_token not found in \[other\]'):
            self.config(context='other')

    def test_default_refers_to_other_context(self):
        self.ini = self.write_raw_ini('d.ini', self.OTHER + self.NETBOX + (
            '[default]\n'
            'context = netbox.invalid\n'))
        self.assertOutput(['walter.internal.lan'], '10.32.1.5\n')
        self.assertEqual(self.config().api_token, 'token')
        self.assertEqual(self.config(context='default').api_token, 'token')
        self.assertEqual(self.config(context='other').api_token, 'other-token')

    def test_default_refers_to_unknown_context(self):
        self.ini = self.write_raw_ini('d.ini', self.OTHER + (
            '[default]\n'
            'context = nope\n'))
        with self.assertRaisesRegex(
                nbdig.StartupError,
                r"context 'nope' \(from \[default\]\) not found in .*"
                r'choose from: other$'):
            self.config()

    def test_default_refers_to_itself(self):
        self.ini = self.write_raw_ini('d.ini', self.OTHER + (
            '[default]\n'
            'context = default\n'))
        with self.assertRaisesRegex(nbdig.StartupError, 'not found'):
            self.config()

    def test_only_one_level(self):
        self.ini = self.write_raw_ini('d.ini', self.OTHER + (
            '[default]\n'
            'context = other\n'
            '\n'
            '[other2]\n'
            'context = other\n'))
        with self.assertRaisesRegex(
                nbdig.StartupError, r'only \[default\] can refer'):
            self.config(context='other2')

    def test_context_and_api_url_conflict(self):
        self.ini = self.write_raw_ini('d.ini', self.OTHER + (
            '[default]\n'
            'context = other\n'
            f'api_url = {API_URL}\n'))
        with self.assertRaisesRegex(nbdig.StartupError, 'choose either'):
            self.config()

    def test_without_default_several_contexts_are_refused(self):
        self.ini = self.write_raw_ini('d.ini', self.OTHER + self.NETBOX)
        code, out, err = self.nbdig('walter.internal.lan')
        self.assertEqual(code, 2)
        self.assertIn(
            'pick one with --context (or add a [default]): '
            'other, netbox.invalid', err)

    def test_two_defaults_are_refused(self):
        self.ini = self.write_raw_ini('d.ini', self.OTHER + (
            '[default]\ncontext = other\n\n[DEFAULT]\ncontext = other\n'))
        with self.assertRaisesRegex(
                nbdig.StartupError, 'several default contexts'):
            self.config()


class FamilyTest(NbdigTestCase):
    def test_default_primary_ip_is_netbox_primary_ip(self):
        # NetBox prefers IPv6 for primary_ip by default.
        self.assertOutput(['walter.example.com'], '2001:db8::5\n')

    def test_ipv4_primary(self):
        self.assertOutput(['-4', 'walter.example.com'], '123.123.123.123\n')

    def test_ipv6_primary(self):
        self.assertOutput(['-6', 'walter.example.com'], '2001:db8::5\n')

    def test_ipv6_primary_missing(self):
        err = self.assertOutput(['-6', 'walter.internal.lan'], '')
        self.assertIn('walter.internal.lan: no primary IPv6 set', err)

    def test_list_ipv4(self):
        self.assertOutput(['-4', 'walter'], (
            'walter.example.com              123.123.123.123\n'
            'walter.internal.lan             10.32.1.5\n'))

    def test_iface_ipv4(self):
        self.assertOutput(['-4', '-i', 'eth', 'walter'], (
            '10.32.1.5\n'
            '123.123.123.123\n'))
        self.assertIn(
            ('family', 4), self.fake.calls_to('/ipam/ip-addresses/')[-1])

    def test_iface_ipv6_verbose_marks_v6_primary(self):
        self.assertOutput(['-6', '-v', '-i', 'eth', 'walter.example.com'], (
            'walter.example.com             [2001:db8::5]'
            '                             eth0             -\n'))

    def test_iface_ipv4_verbose_marks_v4_primary(self):
        self.assertOutput(['-4', '-v', '-i', 'eth', 'walter.example.com'], (
            'walter.example.com             [123.123.123.123] '
            'eth0             -\n'))

    def test_not_with_reverse_lookup(self):
        code, out, err = self.nbdig('-4', '-x', '10.32.1.5')
        self.assertEqual(code, 2)
        self.assertIn('-4/-6 do not apply to -x', err)

    def test_4_and_6_are_exclusive(self):
        code, out, err = self.nbdig('-4', '-6', 'walter')
        self.assertEqual(code, 2)


class MacParseTest(TestCase):
    def test_notations(self):
        for notation in (
                '3c:ec:ef:12:34:56', '3C-EC-EF-12-34-56', '3cec.ef12.3456',
                '3CECEF123456', ' 3c:ec:ef:12:34:56 '):
            self.assertEqual(
                nbdig.user_str2mac(notation), ('3cecef123456', True),
                notation)

    def test_partial(self):
        self.assertEqual(
            nbdig.user_str2mac('3c:ec:ef:12'), ('3cecef12', False))
        self.assertEqual(nbdig.user_str2mac('3cecef1'), ('3cecef1', False))

    def test_bad(self):
        for bad in (
                '', 'zz:zz:zz', '3c:ec', '3c:ec:ef:12:34:56:78', '12:3g'):
            with self.assertRaises(nbdig.UserError, msg=bad):
                nbdig.user_str2mac(bad)

    def test_prefix_pattern(self):
        self.assertEqual(nbdig.mac_prefix_pattern('3cecef'), '3c:ec:ef')
        self.assertEqual(nbdig.mac_prefix_pattern('3cecef1'), '3c:ec:ef:1')


class MacLookupTest(NbdigTestCase):
    def test_full_mac_prints_ip(self):
        self.assertOutput(['-m', '3c:ec:ef:12:34:56'], '10.88.0.17\n')
        self.assertEqual(
            self.fake.calls_to('/dcim/mac-addresses/'),
            [[('mac_address', '3c:ec:ef:12:34:56'), ('limit', 1000)]])

    def test_other_notations(self):
        self.assertOutput(['--mac', '3CECEF123456'], '10.88.0.17\n')
        self.assertOutput(['-m', '3cec.ef12.3456'], '10.88.0.17\n')

    def test_mac_prefix(self):
        self.assertOutput(['-m', '3c:ec:ef:12'], '10.88.0.17\n')
        self.assertOutput(['-m', '3CECEF1'], '10.88.0.17\n')
        self.assertEqual(
            self.fake.calls_to('/dcim/mac-addresses/')[-1],
            [('mac_address__isw', '3c:ec:ef:1'), ('limit', 1000)])

    def test_mac_prefix_is_sorted_by_mac(self):
        pve1 = self.fake.devices[1]
        for name, mac, ip in (
                ('eno3', '3c:ec:ef:12:34:57', '10.88.0.1/24'),
                ('eno2', '3c:ec:ef:12:34:55', '10.88.0.99/24')):
            iface = self.fake.add_interface(pve1, name, mac=mac)
            self.fake.add_ip(ip, iface)
        self.assertOutput(['-m', '3c:ec:ef:12'], (
            '10.88.0.99\n'
            '10.88.0.17\n'
            '10.88.0.1\n'))
        self.assertOutput(['-v', '-m', '3c:ec:ef:12'], (
            'pve1                           3c:ec:ef:12:34:55  10.88.0.99'
            '       eno2             -\n'
            'walter.internal.lan            3c:ec:ef:12:34:56  10.88.0.17'
            '       BMC              -\n'
            'pve1                           3c:ec:ef:12:34:57  10.88.0.1'
            '        eno3             -\n'))

    def test_mac_prefix_is_not_a_substring_search(self):
        code, out, err = self.nbdig('-m', '12:34:56')
        self.assertEqual((code, out, err), (0, '', 'not found\n'))

    def test_mac_prefix_matches_several(self):
        self.assertOutput(['-v', '-m', 'ac1f6b'], (
            'pve1                           ac:1f:6b:00:00:01  10.32.1.7'
            '        eno1             -                "pve1.lan"\n'
            'pve1                           ac:1f:6b:00:00:99  -'
            '                ipmi             -\n'))

    def test_verbose(self):
        self.assertOutput(['-v', '-m', '3c:ec:ef:12:34:56'], (
            'walter.internal.lan            3c:ec:ef:12:34:56  10.88.0.17'
            '       BMC              -\n'))

    def test_vm_interface(self):
        self.assertOutput(['-m', '52:54:00:00:00:01'], (
            '123.123.123.123\n'
            '2001:db8::5\n'))
        self.assertIn(
            ('vminterface_id', self.fake.interfaces[-1]['id']),
            self.fake.calls_to('/ipam/ip-addresses/')[-1])

    def test_family(self):
        self.assertOutput(
            ['-4', '-m', '52:54:00:00:00:01'], '123.123.123.123\n')
        self.assertOutput(['-6', '-m', '52:54:00:00:00:01'], '2001:db8::5\n')

    def test_mac_without_ip(self):
        code, out, err = self.nbdig('-m', 'ac:1f:6b:00:00:99')
        self.assertEqual((code, out), (0, ''))
        self.assertEqual(err, 'ac:1f:6b:00:00:99 (pve1:ipmi): no IP address\n')

    def test_unassigned_mac(self):
        self.fake.mac_addresses.append({
            'id': 999, 'mac_address': '02:00:00:00:00:01',
            'assigned_object_type': None, 'assigned_object_id': None,
            'assigned_object': None})
        self.assertOutput(['-v', '-m', '02:00:00:00:00:01'], (
            '-                              02:00:00:00:00:01  -'
            '                -                -\n'))

    def test_duplicate_mac_warns_and_lists_all(self):
        pve1 = self.fake.devices[1]
        dup = self.fake.add_interface(pve1, 'eno2', mac='3c:ec:ef:12:34:56')
        self.fake.add_ip('10.88.0.18/24', dup)
        # Same MAC: then sorted by host name (pve1 first).
        err = self.assertOutput(['-m', '3c:ec:ef:12:34:56'], (
            '10.88.0.18\n'
            '10.88.0.17\n'))
        self.assertIn('3c:ec:ef:12:34:56 is on 2 interfaces', err)

    def test_with_property(self):
        self.assertOutput(['-m', '3c:ec:ef:12:34:56', '-p', 'serial'], (
            'walter.internal.lan             10.88.0.17       {serial=W1}\n'))

    def test_with_property_verbose(self):
        self.assertOutput(['-v', '-m', 'ac1f6b', '-p', 'status'], (
            'pve1                           ac:1f:6b:00:00:01  10.32.1.7'
            '        eno1             -                {status=offline}\n'
            'pve1                           ac:1f:6b:00:00:99  -'
            '                ipmi             -                '
            '{status=offline}\n'))

    def test_with_property_filter(self):
        pve1 = self.fake.devices[1]
        iface = self.fake.add_interface(pve1, 'eno2', mac='3c:ec:ef:12:34:57')
        self.fake.add_ip('10.88.0.99/24', iface)
        self.assertOutput(
            ['-m', '3cecef', '-p', 'status=offline'], '10.88.0.99\n')
        self.assertOutput(
            ['-m', '3cecef', '-p', 'status=offline', '-p', 'serial'],
            ('pve1                            10.88.0.99       '
             '{status=offline serial=P1}\n'))

    def test_not_found(self):
        code, out, err = self.nbdig('-m', 'ff:ff:ff:ff')
        self.assertEqual((code, out, err), (0, '', 'not found\n'))

    def test_bad_mac(self):
        code, out, err = self.nbdig('-m', 'zz:zz:zz')
        self.assertEqual(code, 1)
        self.assertIn('does not look like a MAC address', err)

    def test_only_one_lookup(self):
        code, out, err = self.nbdig('-m', '3cecef', 'walter')
        self.assertEqual(code, 2)
        self.assertIn("supply one of 'hostfragment', -m 'MAC'", err)


class EtherTest(NbdigTestCase):
    def test_host_shows_primary_interface_mac(self):
        self.assertOutput(['-e', 'walter.internal.lan'], '00:25:90:aa:bb:01\n')
        self.assertOutput(
            ['--ether', 'walter.example.com'], '52:54:00:00:00:01\n')

    def test_host_list_shows_macs_instead_of_ips(self):
        self.assertOutput(['-e', 'walter'], (
            'walter.example.com              52:54:00:00:00:01\n'
            'walter.internal.lan             00:25:90:aa:bb:01\n'))

    def test_host_list_with_properties(self):
        self.assertOutput(['-e', '-p', 'status=offline', 'p'], (
            'pve1                            ac:1f:6b:00:00:01  '
            '{status=offline}\n'))

    def test_verbose_shows_all_macs_and_ips(self):
        self.assertOutput(['-e', '-v', 'walter.internal.lan'], (
            'walter.internal.lan            3c:ec:ef:12:34:56  10.88.0.17'
            '       BMC              -\n'
            'walter.internal.lan            00:25:90:aa:bb:01 [10.32.1.5]'
            '       eth0             -\n'
            'walter.internal.lan            00:25:90:aa:bb:02  -'
            '                eth1             -\n'))

    def test_iface(self):
        self.assertOutput(
            ['-e', '-i', 'bmc', 'walter.internal.lan'], '3c:ec:ef:12:34:56\n')
        self.assertOutput(['-e', '-i', 'eth', 'walter.internal.lan'], (
            '00:25:90:aa:bb:01\n'
            '00:25:90:aa:bb:02\n'))

    def test_iface_without_ip_is_listed(self):
        self.assertOutput(['-e', '-v', '-i', 'ipmi', 'pve1'], (
            'pve1                           ac:1f:6b:00:00:99  -'
            '                ipmi             -\n'))

    def test_family_picks_primary(self):
        self.assertOutput(['-e', '-4', '-v', 'walter.example.com'], (
            'walter.example.com             52:54:00:00:00:01 '
            '[123.123.123.123] eth0             -\n'))

    def test_macs_are_fetched_per_host(self):
        self.nbdig('-e', 'walter.internal.lan')
        walter = self.fake.devices[0]
        self.assertEqual(
            self.fake.calls_to('/dcim/mac-addresses/'),
            [[('device_id', walter['id']), ('limit', 1000)]])

    def test_reverse_ip_shows_mac(self):
        self.assertOutput(['-e', '-x', '10.32.1.5'], '00:25:90:aa:bb:01\n')
        self.assertOutput(['-e', '-x', '10.88.0.17'], '3c:ec:ef:12:34:56\n')
        self.assertOutput(['-e', '-x', '2001:db8::5'], '52:54:00:00:00:01\n')

    def test_reverse_net_shows_macs_in_ip_order(self):
        code, out, err = self.nbdig('-e', '-x', '10.32.1.0/24')
        self.assertEqual(out, (
            '00:25:90:aa:bb:01\n'
            'ac:1f:6b:00:00:01\n'))
        self.assertEqual(
            err, '10.32.1.99 (printer.lan): no MAC address\n')

    def test_reverse_verbose(self):
        self.assertOutput(['-e', '-v', '-x', '10.32.1.0/24'], (
            'walter.internal.lan            00:25:90:aa:bb:01  10.32.1.5'
            '        eth0             -\n'
            'pve1                           ac:1f:6b:00:00:01  10.32.1.7'
            '        eno1             -                "pve1.lan"\n'
            'printer.lan                    -                  10.32.1.99'
            '       -                -                "printer"\n'))

    def test_reverse_with_properties(self):
        self.assertOutput(['-e', '-x', '10.32.1.0/24', '-p', 'status'], (
            'walter.internal.lan             00:25:90:aa:bb:01  '
            '{status=active}\n'
            'pve1                            ac:1f:6b:00:00:01  '
            '{status=offline}\n'
            'printer.lan                     -\n'))
        self.assertOutput(
            ['-e', '-x', '10.32.1.0/24', '-p', 'status=offline'],
            'ac:1f:6b:00:00:01\n')

    def test_reverse_macs_are_fetched_per_interface(self):
        self.nbdig('-e', '-x', '10.32.1.5')
        eth0 = self.fake.interfaces[0]
        self.assertEqual(
            self.fake.calls_to('/dcim/mac-addresses/'),
            [[('interface_id', eth0['id']), ('limit', 1000)]])

    def test_not_with_mac_lookup(self):
        code, out, err = self.nbdig('-e', '-m', '3c:ec:ef:12:34:56')
        self.assertEqual(code, 2)
        self.assertIn('-e applies to host/interface/reverse lookups', err)

    def test_not_with_tree(self):
        code, out, err = self.nbdig('-e', '-t', '-x', '10.32.1.0/24')
        self.assertEqual(code, 2)
        self.assertIn('-e does not apply to -t', err)


class BmcTest(NbdigTestCase):
    def test_bmc_by_name(self):
        self.assertOutput(['-b', 'walter.internal.lan'], '10.88.0.17\n')
        self.assertIn(
            ('name__ie', 'bmc'), self.fake.calls_to('/dcim/interfaces/')[-1])

    def test_bmc_mgmt_only_without_ip(self):
        self.assertOutput(['--bmc', '-e', 'pve1'], 'ac:1f:6b:00:00:99\n')

    def test_bmc_holding_oob_ip(self):
        sw1 = self.fake.add_host('sw1')
        eth0 = self.fake.add_interface(sw1, 'eth0')
        mgmt = self.fake.add_interface(sw1, 'mgmt', mac='0c:00:00:00:00:01')
        self.fake.add_ip('192.0.2.1/24', eth0, primary=True)
        self.fake.add_ip('10.88.0.2/24', mgmt, oob=True)
        self.assertOutput(['-b', 'sw1'], '10.88.0.2\n')
        self.assertOutput(['-b', '-e', 'sw1'], '0c:00:00:00:00:01\n')

    def test_bmc_verbose(self):
        self.assertOutput(['-b', '-v', '*'], (
            'walter.internal.lan             10.88.0.17       BMC'
            '              -\n'))
        self.assertOutput(['-b', '-e', '-v', '*'], (
            'pve1                           ac:1f:6b:00:00:99  -'
            '                ipmi             -\n'
            'walter.internal.lan            3c:ec:ef:12:34:56  10.88.0.17'
            '       BMC              -\n'))

    def test_bmc_inventory_with_properties(self):
        self.assertOutput(['-b', '-e', '-p', 'device_type', '*'], (
            'pve1                            ac:1f:6b:00:00:99  '
            '{device_type=x11-generic}\n'
            'walter.internal.lan             3c:ec:ef:12:34:56  '
            '{device_type=x11-generic}\n'))
        self.assertOutput(['-b', '-p', 'serial', '*'], (
            # pve1 has no BMC IP: no line.
            'walter.internal.lan             10.88.0.17       '
            '{serial=W1}\n'))
        self.assertOutput(['-b', '-e', '-v', '-p', 'serial', 'walter'], (
            'walter.internal.lan            3c:ec:ef:12:34:56  10.88.0.17'
            '       BMC              -                {serial=W1}\n'))

    def test_vms_have_no_bmc(self):
        self.assertOutput(['-b', 'walter.example.com'], '')
        self.assertEqual(
            self.fake.calls_to('/virtualization/virtual-machines/'),
            [[('name__isw', 'walter.example.com'), ('brief', 1),
              ('limit', 1000)]])

    def test_not_with_iface(self):
        code, out, err = self.nbdig('-b', '-i', 'eth0', 'walter')
        self.assertEqual(code, 2)
        self.assertIn("either -b or -i 'IFACE'", err)
