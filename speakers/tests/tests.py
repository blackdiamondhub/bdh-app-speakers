import datetime as dt
import json
import os
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from speakers import enforcer, quiet, service
from speakers.backends import SpeakerError
from speakers.backends import ha as ha_backend
from speakers.backends import sonos


class FakeZone:
    def __init__(self, name, uid, model='Sonos Amp', volume=30):
        self.player_name = name
        self.uid = uid
        self.model = model
        self.volume = volume
        self.mute = False
        self.is_visible = True
        self.group = None
        self.avTransport = MagicMock()
        self.zone_group_state = MagicMock()
        # The tile's strict path reads the topology with its own SOAP call.
        self.zoneGroupTopology = MagicMock()
        self.zoneGroupTopology.send_command.side_effect = (
            lambda action, args=None, **kw: {'ZoneGroupState': topology_xml()})
        self.transport = 'STOPPED'
        self.unjoin = MagicMock(side_effect=self._unjoin)
        self.join = MagicMock(side_effect=self._join)

    def get_speaker_info(self):
        return {'model_name': self.model}

    @property
    def is_coordinator(self):
        return self.group.coordinator is self

    def get_current_transport_info(self):
        return {'current_transport_state': self.transport}

    def get_current_track_info(self):
        return {'title': 'Song', 'artist': 'Band', 'album': '', 'album_art': '',
                'uri': 'x-sonos-vli:RINCON_1:2,spotify:abc'}

    def get_current_media_info(self):
        return {'uri': ''}

    def _unjoin(self):
        rest = [m for m in self.group.members if m is not self]
        if rest and self.group.coordinator is self:
            FakeGroup(rest[0], rest)
        else:
            self.group.members.remove(self)
        FakeGroup(self, [self])

    @property
    def all_groups(self):
        return list({z.group for z in HOUSEHOLD})

    def _join(self, master):
        if self in self.group.members:
            self.group.members.remove(self)
        master.group.members.append(self)
        self.group = master.group


class FakeGroup:
    def __init__(self, coordinator, members):
        self.coordinator = coordinator
        self.members = members
        self.volume = 40
        for m in members:
            m.group = self


HOUSEHOLD = []


def topology_xml(zones=None):
    """``GetZoneGroupState`` as a Sonos speaker answers it, for the fake household."""
    from xml.sax.saxutils import quoteattr
    groups = list({id(z.group): z.group for z in (zones or HOUSEHOLD)}.values())
    out = []
    for g in groups:
        ms = ''.join(f'<ZoneGroupMember UUID={quoteattr(m.uid)} ZoneName={quoteattr(m.player_name)}/>'
                     for m in g.members)
        out.append(f'<ZoneGroup Coordinator={quoteattr(g.coordinator.uid)} ID="{g.coordinator.uid}:1">{ms}</ZoneGroup>')
    return '<ZoneGroupState><ZoneGroups>' + ''.join(out) + '</ZoneGroups><VanishedDevices/></ZoneGroupState>'


def reset():
    sonos._zones.clear()
    sonos._found.clear()
    sonos._zones_at = sonos._found_at = 0.0
    sonos._zones_for = None
    sonos.invalidate()
    service.reset()
    ha_backend.clear_caches()


def household():
    zs = [FakeZone('Dining Room', 'DR'), FakeZone('Top Deck', 'TD'),
          FakeZone('Hot Tub', 'HT'), FakeZone('Office', 'OF', model='Arc Ultra')]
    FakeGroup(zs[0], [zs[0], zs[1]])
    FakeGroup(zs[2], [zs[2]])
    FakeGroup(zs[3], [zs[3]])
    HOUSEHOLD[:] = zs
    return zs


class DiscoveryTests(TestCase):
    def tearDown(self):
        reset()

    @patch('speakers.backends.sonos.soco.discover', return_value=set())
    def test_interface_setting(self, discover):
        with patch.dict(os.environ, {'BDH_SPEAKERS_INTERFACE': '10.0.0.5'}):
            sonos._discover_sonos(timeout=1)
        discover.assert_called_once_with(timeout=1, interface_addr='10.0.0.5')

    @override_settings(BDH_SONOS_CONTROL_INTERFACE='10.0.0.9', SONOS_INTERFACE='10.0.0.9')
    @patch('speakers.backends.sonos.soco.discover', return_value=set())
    def test_old_sonos_control_names_are_ignored(self, discover):
        with patch.dict(os.environ, {'BDH_SONOS_CONTROL_INTERFACE': '10.0.0.9', 'SONOS_INTERFACE': '10.0.0.9'}):
            os.environ.pop('BDH_SPEAKERS_INTERFACE', None)
            sonos._discover_sonos()
        discover.assert_called_once_with()

    def test_only_amps_are_controllable(self):
        with patch('speakers.backends.sonos._discover_sonos', return_value=set(household())):
            names = sorted(z.player_name for z in sonos.zones(force=True).values())
        self.assertEqual(names, ['Dining Room', 'Hot Tub', 'Top Deck'])

    @override_settings(BDH_SPEAKERS_MODELS='*')
    def test_star_controls_every_model(self):
        zs = household()
        zs[3].get_speaker_info = MagicMock(side_effect=OSError('unreachable'))
        with patch('speakers.backends.sonos._discover_sonos', return_value=set(zs)):
            names = sorted(z.player_name for z in sonos.zones(force=True).values())
        self.assertEqual(names, ['Dining Room', 'Hot Tub', 'Office', 'Top Deck'])


class SiteConfigTests(TestCase):
    def test_default_preset_is_everywhere(self):
        from django.conf import settings
        with override_settings():
            if hasattr(settings, 'BDH_SPEAKERS_PRESETS'):  # the hub's site.toml may set it
                delattr(settings, 'BDH_SPEAKERS_PRESETS')
            self.assertEqual([p['rooms'] for p in sonos.presets()], ['*'])

    @override_settings(BDH_SPEAKERS_ROOMS={'Kitchen': {'label': 'Kitchen', 'icon': 'fa-utensils'}})
    def test_rooms_from_django_setting(self):
        self.assertEqual(sonos._meta('Kitchen'), {'label': 'Kitchen', 'floor': 'other', 'icon': 'fa-utensils'})
        self.assertEqual(sonos._meta('Den'), {'label': 'Den', 'floor': 'other', 'icon': 'fa-volume-high'})

    def test_presets_from_env_json(self):
        env = {'BDH_SPEAKERS_PRESETS': json.dumps([{'id': 'kd', 'label': 'K + D', 'rooms': ['Kitchen', 'Deck']}])}
        with patch.dict(os.environ, env):
            self.assertEqual(sonos.presets()[0]['rooms'], ['Kitchen', 'Deck'])

    def test_bad_env_json_falls_back(self):
        with patch.dict(os.environ, {'BDH_SPEAKERS_PRESETS': '[oops'}):
            self.assertEqual(sonos.presets(), sonos.DEFAULT_PRESETS)


class SnapshotTests(TestCase):
    def setUp(self):
        self.zs = household()
        self.zs[0].transport = 'PLAYING'
        sonos._zones.clear()
        sonos._zones.update({z.uid: z for z in self.zs[:3]})
        sonos._zones_at = float('inf')

    def tearDown(self):
        reset()

    def test_groups_rooms_and_source(self):
        snap = sonos.snapshot(force=True)
        groups = {g['id']: g for g in snap['groups']}
        self.assertEqual(set(groups), {'DR', 'HT'})
        self.assertEqual(sorted(groups['DR']['members']), ['DR', 'TD'])
        self.assertEqual(groups['DR']['state'], 'PLAYING')
        self.assertEqual(groups['DR']['source']['name'], 'Spotify Connect')
        labels = {r['label'] for r in snap['rooms']}
        self.assertEqual(labels, {'Dining Room', 'Top Deck', 'Hot Tub'})
        self.assertNotIn('OF', [r['uid'] for r in snap['rooms']])

    def test_coordinator_leaving_hands_off(self):
        sonos.leave('DR')
        self.zs[0].avTransport.DelegateGroupCoordinationTo.assert_called_once()
        args = self.zs[0].avTransport.DelegateGroupCoordinationTo.call_args[0][0]
        self.assertIn(('NewCoordinator', 'TD'), args)
        self.zs[0].unjoin.assert_not_called()

    def test_coordinator_leaving_falls_back_to_regrouping(self):
        self.zs[0].avTransport.DelegateGroupCoordinationTo.side_effect = Exception('nope')
        self.zs[2].join(self.zs[0])
        sonos.leave('DR')
        self.zs[0].unjoin.assert_called_once()
        self.assertIs(self.zs[2].group.coordinator, self.zs[1])

    def test_member_leaving_just_unjoins(self):
        sonos.leave('TD')
        self.zs[1].unjoin.assert_called_once()

    def test_preset_keeps_playing_coordinator(self):
        coord = sonos.set_group(['Top Deck', 'Hot Tub', 'Dining Room'])
        self.assertEqual(coord, 'DR')
        self.assertIs(self.zs[2].group.coordinator, self.zs[0])

    def test_preset_drops_rooms_not_in_it(self):
        sonos.set_group(['Dining Room', 'Hot Tub'])
        self.zs[1].unjoin.assert_called_once()
        self.assertIs(self.zs[2].group.coordinator, self.zs[0])

    def _lower_deck_with_hot_tub(self):
        ld = FakeZone('Lower Deck', 'LD')
        FakeGroup(self.zs[2], [self.zs[2], ld])
        HOUSEHOLD.append(ld)
        sonos._zones['LD'] = ld
        return ld

    def test_set_rooms_pulls_room_from_another_group(self):
        ld = self._lower_deck_with_hot_tub()
        self.assertEqual(sonos.set_rooms('DR', ['DR', 'TD', 'LD']), 'DR')
        self.assertIs(ld.group.coordinator, self.zs[0])
        self.assertEqual(self.zs[2].group.members, [self.zs[2]])

    @patch('speakers.backends.sonos.time.sleep')
    def test_set_rooms_unticking_coordinator_keeps_the_rest(self, sleep):
        self.zs[0].avTransport.DelegateGroupCoordinationTo.side_effect = Exception('nope')
        self.assertEqual(sonos.set_rooms('DR', ['TD', 'HT']), 'TD')
        self.assertIs(self.zs[2].group.coordinator, self.zs[1])
        self.assertEqual(self.zs[0].group.members, [self.zs[0]])

    def test_set_rooms_from_solo_player(self):
        self.assertEqual(sonos.set_rooms('HT', ['HT', 'TD']), 'HT')
        self.assertIs(self.zs[1].group.coordinator, self.zs[2])
        self.assertEqual(self.zs[0].group.members, [self.zs[0]])

    def test_set_rooms_needs_a_room(self):
        with self.assertRaises(sonos.SonosError):
            sonos.set_rooms('DR', [])

    def test_ungroup_all(self):
        sonos.ungroup_all()
        self.zs[1].unjoin.assert_called_once()
        self.zs[0].unjoin.assert_not_called()

    NIGHT = {'active': True, 'limit': 25, 'end': '07:00', 'rooms': ['Top Deck', 'Hot Tub']}

    def test_night_limit_caps_outdoor_room_volume(self):
        with patch('speakers.quiet.status', return_value=self.NIGHT):
            sonos.set_room_volume('TD', 80)
            sonos.set_room_volume('DR', 80)
        self.assertEqual(self.zs[1].volume, 25)
        self.assertEqual(self.zs[0].volume, 80)

    def test_night_limit_caps_group_only_when_all_rooms_limited(self):
        with patch('speakers.quiet.status', return_value=self.NIGHT):
            sonos.set_group_volume('HT', 70)
            sonos.set_group_volume('DR', 70)
        self.assertEqual(self.zs[2].group.volume, 25)
        self.assertEqual(self.zs[0].group.volume, 70)

    def test_inactive_night_limit_does_not_cap(self):
        with patch('speakers.quiet.status', return_value=dict(self.NIGHT, active=False)):
            sonos.set_room_volume('TD', 80)
        self.assertEqual(self.zs[1].volume, 80)


QUIET_ENV = {'BDH_SPEAKERS_QUIET_ENABLED': 'true', 'BDH_SPEAKERS_QUIET_START': '22:00',
             'BDH_SPEAKERS_QUIET_END': '07:00', 'BDH_SPEAKERS_QUIET_LIMIT': '25',
             'BDH_SPEAKERS_QUIET_ROOMS': '["Top Deck", "Hot Tub"]'}


def at(h, m=0, day=18):
    return dt.datetime(2026, 11, day, h, m, tzinfo=dt.timezone.utc)


class QuietHoursTests(TestCase):
    def setUp(self):
        quiet.app_state(quiet.APP_ID).delete(quiet.OVERRIDE_KEY)
        quiet.invalidate()
        env = patch.dict(os.environ, QUIET_ENV)
        env.start()
        self.addCleanup(env.stop)

    def test_window_crossing_midnight(self):
        s, e = dt.time(22), dt.time(7)
        self.assertEqual(quiet.window(at(23), s, e), (True, at(7, day=19)))
        self.assertEqual(quiet.window(at(3), s, e), (True, at(7)))
        self.assertEqual(quiet.window(at(7), s, e), (False, None))
        self.assertEqual(quiet.window(at(12), s, e), (False, None))

    def test_same_day_window_and_empty_window(self):
        self.assertEqual(quiet.window(at(13), dt.time(12), dt.time(14)), (True, at(14)))
        self.assertEqual(quiet.window(at(13), dt.time(9), dt.time(9)), (False, None))

    def test_active_inside_window(self):
        q = quiet.compute(at(23))
        self.assertEqual((q['active'], q['limit'], q['rooms']), (True, 25, ['Top Deck', 'Hot Tub']))
        self.assertFalse(quiet.compute(at(12))['active'])

    def test_off_when_disabled_or_no_rooms(self):
        with patch.dict(os.environ, {'BDH_SPEAKERS_QUIET_ENABLED': 'false'}):
            self.assertIsNone(quiet.compute(at(23)))
        with patch.dict(os.environ, {'BDH_SPEAKERS_QUIET_ROOMS': '[]'}):
            self.assertIsNone(quiet.compute(at(23)))

    def test_lift_lasts_until_the_window_ends(self):
        quiet.lift(True, now=at(23))
        self.assertTrue(quiet.compute(at(23, 30))['lifted'])
        self.assertFalse(quiet.compute(at(23, 30))['active'])
        self.assertTrue(quiet.compute(at(6, 59, day=19))['lifted'])
        # The next night the limit is back on its own.
        self.assertTrue(quiet.compute(at(23, day=19))['active'])

    def test_restore_after_lift(self):
        quiet.lift(True, now=at(23))
        quiet.lift(False)
        self.assertTrue(quiet.compute(at(23, 30))['active'])

    def test_lift_outside_window_is_refused(self):
        with self.assertRaises(quiet.QuietError):
            quiet.lift(True, now=at(12))

    def test_cap_for_needs_every_room_limited(self):
        with patch('speakers.quiet.status', return_value=quiet.compute(at(23))):
            self.assertEqual(quiet.cap_for(['Top Deck', 'Hot Tub']), 25)
            self.assertIsNone(quiet.cap_for(['Top Deck', 'Dining Room']))
            self.assertIsNone(quiet.cap_for([]))

    def test_bad_setting_means_no_limit(self):
        with patch('speakers.quiet.compute', side_effect=ValueError('bad')):
            self.assertIsNone(quiet.status(force=True))


class QuietViewTests(TestCase):
    def setUp(self):
        quiet.app_state(quiet.APP_ID).delete(quiet.OVERRIDE_KEY)
        self.addCleanup(quiet.app_state(quiet.APP_ID).delete, quiet.OVERRIDE_KEY)

    def post(self, body):
        return self.client.post(reverse('speakers_action'), json.dumps(body), content_type='application/json')

    @patch('speakers.views.quiet.lift')
    def test_only_admins_can_lift(self, lift):
        self.assertEqual(self.post({'action': 'quiet_override', 'lift': True}).status_code, 403)
        lift.assert_not_called()

    @patch('speakers.views.enforcer.wake')
    @patch('speakers.views.service.snapshot', return_value={'rooms': [], 'groups': [], 'presets': []})
    @patch('speakers.views.quiet.lift')
    @patch('speakers.views.is_admin', return_value=True)
    def test_admin_lifts_and_restores(self, admin, lift, snap, wake):
        res = self.post({'action': 'quiet_override', 'lift': True})
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.json()['admin'])
        lift.assert_called_once_with(True)
        wake.assert_not_called()
        self.post({'action': 'quiet_override', 'lift': False})
        lift.assert_called_with(False)
        wake.assert_called_once()

    @patch('speakers.views.quiet.lift', side_effect=quiet.QuietError("Quiet hours aren't on right now"))
    @patch('speakers.views.is_admin', return_value=True)
    def test_lift_outside_window_is_a_400(self, admin, lift):
        res = self.post({'action': 'quiet_override', 'lift': True})
        self.assertEqual(res.status_code, 400)
        self.assertIn("aren't on", res.json()['error'])

    @patch('speakers.views.is_admin', return_value=True)
    def test_lift_must_be_a_bool(self, admin):
        self.assertEqual(self.post({'action': 'quiet_override', 'lift': 'yes'}).status_code, 400)

    @patch('speakers.views.service.snapshot', return_value={'rooms': [], 'groups': [], 'presets': []})
    def test_state_says_not_admin(self, snap):
        self.assertFalse(self.client.get(reverse('speakers_state')).json()['admin'])


class EnforcerTests(TestCase):
    def setUp(self):
        self.zs = household()
        self.addCleanup(enforcer._subs.clear)

    def test_does_not_start_under_tests(self):
        self.assertFalse(enforcer.should_start(['manage.py', 'test']))
        self.assertTrue(enforcer.should_start(['/x/bdh_sdk/runtime/__main__.py']))

    def test_sweep_turns_limited_rooms_down(self):
        self.zs[1].volume = 60
        self.zs[0].volume = 60
        night = {'active': True, 'limit': 25, 'rooms': ['Top Deck']}
        with patch('speakers.quiet.status', return_value=night), \
                patch('speakers.backends.sonos._discover_all', return_value={z.uid: z for z in self.zs}), \
                patch('speakers.enforcer._subscribe') as sub:
            enforcer.sweep()
        self.assertEqual((self.zs[1].volume, self.zs[0].volume), (25, 60))
        sub.assert_called_once_with('Top Deck', self.zs[1])

    def test_event_over_the_limit_turns_down(self):
        night = {'active': True, 'limit': 25, 'rooms': ['Top Deck']}
        with patch('speakers.quiet.status', return_value=night), \
                patch('speakers.backends.sonos._pool') as pool:
            enforcer._on_event('Top Deck', self.zs[1])(MagicMock(variables={'volume': {'Master': '70'}}))
            pool.submit.assert_called_once_with(enforcer._limit_zone, self.zs[1], 25)
            pool.submit.reset_mock()
            enforcer._on_event('Top Deck', self.zs[1])(MagicMock(variables={'volume': {'Master': '20'}}))
            pool.submit.assert_not_called()

    def test_sweep_drops_subscriptions_when_limit_ends(self):
        sub = MagicMock()
        enforcer._subs['Top Deck'] = sub
        with patch('speakers.quiet.status', return_value=None):
            enforcer.sweep()
        sub.unsubscribe.assert_called_once()
        self.assertEqual(enforcer._subs, {})

class SourceTests(TestCase):
    def test_sources(self):
        self.assertEqual(sonos.source_for('x-sonos-vli:RINCON_1:2,spotify:x', {})['name'], 'Spotify Connect')
        self.assertEqual(sonos.source_for('x-sonos-vli:RINCON_1:1,airplay:x', {})['name'], 'AirPlay')
        self.assertEqual(sonos.source_for('x-sonos-htastream:RINCON_1:spdif', {})['name'], 'TV')
        self.assertIsNone(sonos.source_for('', {}))


class ViewTests(TestCase):
    def test_page_renders_without_spotify(self):
        res = self.client.get(reverse('speakers'))
        self.assertEqual(res.status_code, 200)
        content = res.content.decode()
        self.assertIn('id="picker"', content)
        self.assertNotIn('spotify_search', content)

    @patch('speakers.views.service.snapshot', return_value={'rooms': [], 'groups': [], 'presets': []})
    def test_state_json(self, snap):
        res = self.client.get(reverse('speakers_state'))
        self.assertEqual(res.json()['groups'], [])

    @patch('speakers.views.service.snapshot', side_effect=OSError('down'))
    def test_state_unreachable(self, snap):
        self.assertEqual(self.client.get(reverse('speakers_state')).status_code, 503)

    def post(self, body):
        return self.client.post(reverse('speakers_action'), json.dumps(body), content_type='application/json')

    def test_unknown_action_rejected(self):
        self.assertEqual(self.post({'action': 'format_disk'}).status_code, 400)

    @override_settings(BDH_SPEAKERS_PRESETS=[
        {'id': 'dining_deck', 'label': 'Dining + Top Deck', 'rooms': ['Dining Room', 'Top Deck']}])
    @patch('speakers.views.time.sleep')
    @patch('speakers.views.service.snapshot', return_value={'rooms': [], 'groups': [], 'presets': []})
    @patch('speakers.views.service.set_group', return_value='DR')
    def test_preset_action(self, set_group, snap, sleep):
        res = self.post({'action': 'preset', 'preset': 'dining_deck'})
        set_group.assert_called_once_with(['Dining Room', 'Top Deck'])
        self.assertEqual(res.json()['selected'], 'DR')

    @patch('speakers.views.service.snapshot', return_value={'rooms': [], 'groups': [], 'presets': []})
    @patch('speakers.views.service.set_room_volume')
    def test_room_volume_action(self, set_vol, snap):
        self.assertEqual(self.post({'action': 'room_volume', 'room': 'DR', 'volume': 20}).status_code, 200)
        set_vol.assert_called_once_with('DR', 20)

    @patch('speakers.views.time.sleep')
    @patch('speakers.views.service.snapshot', return_value={'rooms': [], 'groups': [], 'presets': []})
    @patch('speakers.views.service.set_rooms', return_value='DR')
    def test_set_rooms_action(self, set_rooms, snap, sleep):
        res = self.post({'action': 'set_rooms', 'room': 'DR', 'rooms': ['DR', 'HT']})
        self.assertEqual(res.status_code, 200)
        set_rooms.assert_called_once_with('DR', ['DR', 'HT'])

    @patch('speakers.views.service.set_rooms', side_effect=RuntimeError('timeout'))
    def test_speaker_failure_is_reported(self, set_rooms):
        self.assertEqual(self.post({'action': 'set_rooms', 'room': 'HT', 'rooms': ['HT', 'DR']}).status_code, 502)

class SpeakerPickerTests(TestCase):
    """The "Speakers to show" setting picks rooms by uid instead of by model."""

    def setUp(self):
        self.zs = household()
        p = patch('speakers.backends.sonos._discover_sonos', side_effect=lambda **kw: set(self.found))
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(reset)
        self.found = list(self.zs)

    def names(self, **kw):
        return sorted(z.player_name for z in sonos.zones(**kw).values())

    @override_settings(BDH_SPEAKERS_SPEAKERS=['OF', 'HT'])
    def test_picked_uids_override_the_model_filter(self):
        self.assertEqual(self.names(force=True), ['Hot Tub', 'Office'])

    @override_settings(BDH_SPEAKERS_SPEAKERS=[])
    def test_nothing_picked_shows_nothing(self):
        self.assertEqual(self.names(force=True), [])

    def test_changing_the_pick_skips_the_cache(self):
        with override_settings(BDH_SPEAKERS_SPEAKERS=['DR']):
            self.assertEqual(self.names(), ['Dining Room'])
        with override_settings(BDH_SPEAKERS_SPEAKERS=['TD']):
            self.assertEqual(self.names(), ['Top Deck'])

    def test_choices_list_every_room_and_offline_picks(self):
        self.assertEqual([label for _, label in sonos.speaker_choices()],
                         ['Dining Room (Sonos Amp)', 'Hot Tub (Sonos Amp)',
                          'Office (Arc Ultra)', 'Top Deck (Sonos Amp)'])
        self.found = self.zs[:3]
        sonos._found_at = 0.0
        with override_settings(BDH_SPEAKERS_SPEAKERS=['OF', 'GONE']):
            choices = dict(sonos.speaker_choices())
        self.assertEqual(choices['OF'], 'Office (Arc Ultra) \u2013 offline')
        self.assertEqual(choices['GONE'], 'GONE \u2013 offline')


class HomeTheatreTests(TestCase):
    """A soundbar's bonded sub and surrounds are part of its room, never group members."""

    def setUp(self):
        self.zs = household()
        bar = self.zs[3]
        self.sats = [FakeZone('Office', 'SL'), FakeZone('Office', 'SR'), FakeZone('Sub 4', 'SUB')]
        for s in self.sats:
            s.is_visible = False
            s.unjoin = MagicMock(side_effect=Exception('UPnP Error 800'))
            s.join = MagicMock(side_effect=Exception('UPnP Error 800'))
        FakeGroup(bar, [bar, *self.sats])
        HOUSEHOLD.extend(self.sats)
        sonos._zones.clear()
        sonos._zones.update({z.uid: z for z in self.zs})
        sonos._zones_at = float('inf')
        self.addCleanup(reset)

    def test_snapshot_shows_the_soundbar_alone(self):
        snap = sonos.snapshot(force=True)
        groups = {g['id']: g['members'] for g in snap['groups']}
        self.assertEqual(groups['OF'], ['OF'])
        self.assertEqual(sorted(r['uid'] for r in snap['rooms']), ['DR', 'HT', 'OF', 'TD'])

    def test_ungroup_leaves_satellites_alone(self):
        sonos.ungroup('OF')
        for s in self.sats:
            s.unjoin.assert_not_called()

    def test_ungroup_all_skips_home_theatre_and_splits_real_groups(self):
        sonos.ungroup_all()
        for s in self.sats:
            s.unjoin.assert_not_called()
        self.assertEqual(self.zs[1].group.members, [self.zs[1]])

    def test_soundbar_joins_without_handing_off_to_its_sub(self):
        sonos.set_rooms('DR', ['DR', 'TD', 'OF'])
        self.zs[3].avTransport.DelegateGroupCoordinationTo.assert_not_called()
        self.assertIs(self.zs[3].group.coordinator, self.zs[0])

    def test_preset_with_home_theatre(self):
        sonos.set_group(['Office', 'Hot Tub'])
        self.zs[3].avTransport.DelegateGroupCoordinationTo.assert_not_called()
        for s in self.sats:
            s.unjoin.assert_not_called()
        self.assertIs(self.zs[3].group.coordinator, self.zs[2])


class PickedGroupTests(TestCase):
    """Groups that mix picked and unpicked rooms."""

    def setUp(self):
        self.zs = household()
        for z in self.zs:
            z.pause = MagicMock()
            z.play = MagicMock()
        self.addCleanup(reset)

    def show(self, *uids):
        sonos._zones.clear()
        sonos._zones.update({z.uid: z for z in self.zs if z.uid in uids})
        sonos._zones_at = float('inf')

    def test_unpicked_members_are_greyed_guests(self):
        self.show('TD')
        snap = sonos.snapshot(force=True)
        self.assertEqual([g['id'] for g in snap['groups']], ['DR'])
        shown = {r['uid']: r['shown'] for r in snap['rooms']}
        self.assertEqual(shown, {'TD': True, 'DR': False})

    def test_ungroup_pauses_an_unpicked_coordinator(self):
        self.show('TD')
        self.zs[0].transport = 'PLAYING'
        sonos.ungroup('DR')
        self.zs[1].unjoin.assert_called_once()
        self.zs[0].pause.assert_called_once()

    def test_ungroup_keeps_a_picked_coordinator_playing(self):
        self.show('DR', 'TD')
        self.zs[0].transport = 'PLAYING'
        sonos.ungroup('DR')
        self.assertEqual(self.zs[1].group.members, [self.zs[1]])
        self.zs[0].pause.assert_not_called()

    def test_ungroup_all_leaves_unpicked_groups_alone(self):
        self.show('HT')
        sonos.ungroup_all()
        self.zs[1].unjoin.assert_not_called()
        self.assertEqual(len(self.zs[0].group.members), 2)

    def test_pause_all_skips_the_tv(self):
        self.show('DR', 'TD', 'HT')
        self.zs[0].transport = self.zs[2].transport = 'PLAYING'
        self.zs[0].get_current_media_info = lambda: {'uri': 'x-sonos-htastream:RINCON_DR:spdif'}
        sonos.pause_all()
        self.zs[0].pause.assert_not_called()
        self.zs[2].pause.assert_called_once()

    def test_play_pause_refused_on_tv(self):
        self.show('DR', 'TD')
        self.zs[0].get_current_media_info = lambda: {'uri': 'x-sonos-htastream:RINCON_DR:spdif'}
        with self.assertRaises(sonos.SonosError):
            sonos.transport('DR', 'pause')
        self.assertTrue(sonos.snapshot(force=True)['groups'][0]['tv'])

    @patch('speakers.views.time.sleep')
    @patch('speakers.views.service.snapshot', return_value={'rooms': [], 'groups': [], 'presets': []})
    @patch('speakers.views.service.ungroup')
    def test_ungroup_action(self, ungroup, snap, sleep):
        res = self.client.post(reverse('speakers_action'), json.dumps({'action': 'ungroup', 'group': 'DR'}),
                               content_type='application/json')
        self.assertEqual(res.status_code, 200)
        ungroup.assert_called_once_with('DR')


# Production-shaped ids, as service.snapshot() reports them (backend-prefixed;
# HA ids also carry the HA instance). Bare ids like 'DR' hid #22: the SDK drops
# rows whose id isn't [-a-zA-Z0-9_]+.
DR = 'sonos:RINCON_000E58A1B2C301400'
TD = 'sonos:RINCON_000E58D4E5F601400'
HT = 'ha:lodge:media_player.hot_tub'
HT_MI = 'ha:mi:media_player.hot_tub'


def rid(gid, members=None):
    from speakers import homepage
    return homepage.row_id(gid, members or ([DR, TD] if gid == DR else [gid]))


def snap(*states):
    """A snapshot with groups DR (Dining Room + Top Deck, Sonos) and HT (Hot Tub, HA)."""
    rooms = [{'uid': DR, 'label': 'Dining'}, {'uid': TD, 'label': 'Top Deck'},
             {'uid': HT, 'label': 'Hot Tub'}]
    groups = [{'id': DR, 'members': [DR, TD], 'state': states[0], 'title': 'Song',
               'artist': 'Band', 'art': 'http://10.0.0.5:1400/getaa?x'},
              {'id': HT, 'members': [HT], 'state': states[1], 'title': '', 'artist': '', 'art': ''}]
    return {'rooms': rooms, 'groups': groups}


class HomepageTileTests(TestCase):
    def setUp(self):
        from django.core.cache import cache
        cache.clear()
        self.now = 1000.0
        p = patch('speakers.homepage.time.time', side_effect=lambda: self.now)
        p.start()
        self.addCleanup(p.stop)

    def status(self, *states):
        from speakers import homepage
        with patch('speakers.homepage.service.snapshot', return_value=snap(*states)):
            return homepage.status()

    def test_lists_only_playing_groups(self):
        s = self.status('PLAYING', 'PAUSED_PLAYBACK')
        self.assertEqual(s.text, '1 playing')
        self.assertEqual(s.refresh, 3)
        (row,) = s.rows
        self.assertEqual((row.id, row.title, row.detail),
                         (rid(DR), 'Dining + Top Deck', 'Song – Band'))
        self.assertEqual([a.id for a in row.actions], ['pause', 'next'])
        self.assertEqual([a.id for a in s.actions], ['pause_all'])

    def test_nothing_playing_shows_no_status(self):
        self.assertIsNone(self.status('PAUSED_PLAYBACK', 'STOPPED'))

    def test_paused_group_stays_dimmed_during_grace(self):
        self.status('PLAYING', 'STOPPED')
        self.now += 60
        s = self.status('PAUSED_PLAYBACK', 'STOPPED')
        self.assertEqual(s.text, 'Paused')
        self.assertTrue(s.rows[0].dimmed)
        self.assertEqual(s.rows[0].actions[0].id, 'play')
        self.now += 300
        self.assertIsNone(self.status('PAUSED_PLAYBACK', 'STOPPED'))

    @override_settings(BDH_SPEAKERS_PAUSE_GRACE=1)
    def test_grace_setting(self):
        self.status('PLAYING', 'STOPPED')
        self.now += 30
        self.assertIsNotNone(self.status('PAUSED_PLAYBACK', 'STOPPED'))
        self.now += 59
        self.assertIsNotNone(self.status('PAUSED_PLAYBACK', 'STOPPED'))
        self.now += 2
        self.assertIsNone(self.status('PAUSED_PLAYBACK', 'STOPPED'))

    @patch('speakers.homepage.service.transport_exact')
    def test_row_pause_shows_at_once(self, transport):
        from speakers import homepage
        self.status('PLAYING', 'STOPPED')
        with patch('speakers.homepage.service.snapshot', return_value=snap('PLAYING', 'STOPPED')):
            homepage.run_action(rid(DR), 'pause')
        transport.assert_called_once_with(DR, [DR, TD], 'pause')
        s = self.status('PLAYING', 'STOPPED')  # speakers haven't caught up yet
        self.assertTrue(s.rows[0].dimmed)

    @patch('speakers.homepage.service.transport')
    @patch('speakers.homepage.service.pause_all')
    def test_pause_all_then_resume(self, pause_all, transport):
        from speakers import homepage
        self.status('PLAYING', 'PLAYING')
        homepage.run_action('', 'pause_all')
        pause_all.assert_called_once()
        self.now += 10
        s = self.status('PAUSED_PLAYBACK', 'PAUSED_PLAYBACK')
        self.assertEqual([a.id for a in s.actions], ['resume'])
        homepage.run_action('', 'resume')
        self.assertEqual(sorted(c.args for c in transport.call_args_list), sorted([(DR, 'play'), (HT, 'play')]))

    @patch('speakers.homepage.service.transport_exact')
    def test_unknown_action(self, transport):
        from speakers import homepage
        with patch('speakers.homepage.service.snapshot', return_value=snap('PLAYING', 'PLAYING')):
            with self.assertRaises(SpeakerError):
                homepage.run_action(rid(DR), 'format_disk')
        transport.assert_not_called()

    def test_snapshot_failure_hides_status(self):
        from speakers import homepage
        with patch('speakers.homepage.service.snapshot', side_effect=OSError('down')):
            self.assertIsNone(homepage.status())

    def test_tv_groups_are_left_off(self):
        from speakers import homepage
        data = snap('PLAYING', 'PLAYING')
        data['groups'][0]['tv'] = True
        with patch('speakers.homepage.service.snapshot', return_value=data):
            s = homepage.status()
        self.assertEqual([r.id for r in s.rows], [rid(HT)])


class TileWireTests(TestCase):
    """The tile as the hub receives it: through the real SDK hook (#22).

    Every row id must survive ``bdh_sdk.hooks.status_value`` and every
    declared row action must reach the wire; a button pressed on the wire row
    must act on exactly that backend group.
    """

    def setUp(self):
        from django.core.cache import cache
        cache.clear()
        from speakers.plugin import spec
        self.spec = spec

    def wire(self, data):
        """``data`` as the status the hub gets; fails if the SDK dropped anything."""
        from bdh_sdk import hooks
        from speakers import homepage
        with patch('speakers.homepage.service.snapshot', return_value=data):
            declared = homepage.status()
            value = hooks.run(self.spec, 'status')
        self.assertEqual([r['id'] for r in value.get('rows', ())], [r.id for r in declared.rows],
                         'the SDK dropped a row')
        for row, sent in zip(declared.rows, value['rows']):
            self.assertEqual([a['id'] for a in sent['actions']], [a.id for a in row.actions],
                             'the SDK dropped a row action')
        self.assertEqual([a['id'] for a in value.get('actions', ())], [a.id for a in declared.actions])
        return value

    def press(self, data, rid, action):
        from bdh_sdk import hooks
        with patch('speakers.homepage.service.snapshot', return_value=data):
            return hooks.run(self.spec, 'run_action', row_id=rid, action_id=action)

    def test_playing_rows_offer_pause_and_next_on_the_wire(self):
        value = self.wire(snap('PLAYING', 'PLAYING'))
        self.assertEqual(len(value['rows']), 2)
        for row in value['rows']:
            self.assertEqual([a['id'] for a in row['actions']], ['pause', 'next'])
            self.assertEqual([a['primary'] for a in row['actions']], [True, False])

    def test_paused_rows_offer_play_and_next_on_the_wire(self):
        from speakers import homepage
        self.wire(snap('PLAYING', 'PLAYING'))
        with patch('speakers.homepage.service.snapshot', return_value=snap('PAUSED_PLAYBACK', 'PLAYING')):
            homepage.status()  # DR is now recently paused
        value = self.wire(snap('PAUSED_PLAYBACK', 'PLAYING'))
        rows = {r['id']: r for r in value['rows']}
        self.assertEqual([a['id'] for a in rows[rid(DR)]['actions']], ['play', 'next'])
        self.assertTrue(rows[rid(DR)]['dimmed'])
        self.assertEqual([a['id'] for a in rows[rid(HT)]['actions']], ['pause', 'next'])

    @patch('speakers.homepage.service.transport_exact')
    def test_wire_buttons_act_on_the_exact_group(self, transport):
        data = snap('PLAYING', 'PLAYING')
        data['rooms'].append({'uid': HT_MI, 'label': 'Hot Tub (MI)'})
        data['groups'].append({'id': HT_MI, 'members': [HT_MI], 'state': 'PLAYING',
                               'title': '', 'artist': '', 'art': ''})
        value = self.wire(data)
        ids = [r['id'] for r in value['rows']]
        self.assertEqual(len(set(ids)), 3, 'two HA instances with the same entity need their own rows')
        for row, gid in zip(ids, (DR, HT, HT_MI)):
            for action in ('next', 'pause'):
                transport.reset_mock()
                self.press(data, row, action)
                transport.assert_called_once_with(gid, [DR, TD] if gid == DR else [gid], action)

    def test_row_ids_round_trip(self):
        from bdh_sdk.hooks import _SLUG
        from speakers import homepage
        for gid in (DR, HT, HT_MI, 'RINCON_LEGACY01400', 'ha:x:media_player.k\u00fcche', 'a'):
            for members in ([gid], [gid, TD], [TD, gid]):
                r = homepage.row_id(gid, members)
                self.assertTrue(_SLUG.fullmatch(r), r)
                self.assertEqual(homepage.group_id(r), gid)
        self.assertEqual(homepage.row_id(DR, [DR, TD]), homepage.row_id(DR, [TD, DR]))
        self.assertNotEqual(homepage.row_id(DR, [DR, TD]), homepage.row_id(DR, [DR]))

    @patch('speakers.homepage.service.transport_exact')
    @patch('speakers.homepage.service.transport')
    def test_bad_row_ids_are_refused(self, transport, exact):
        from speakers import homepage
        good = rid(DR)
        body = good.rsplit('-', 1)[0]
        too_long = homepage.row_id('sonos:' + 'R' * 200, ['x'])
        bad = ('DR', DR, 'g-', 'g-!!', good.upper(), good + '=', good + 'a', 'x' + good, body,
               body + '-', body + '-AAAAAAAA', body + '-aaaa aaa', good.replace('-', '_'), too_long, None, '')
        for r in bad:
            with self.subTest(rid=r), self.assertRaises(SpeakerError):
                self.press(snap('PLAYING', 'PLAYING'), r, 'next')
        transport.assert_not_called()
        exact.assert_not_called()

    @patch('speakers.homepage.service.transport_exact')
    @patch('speakers.homepage.service.transport')
    def test_group_gone_since_the_tile_drew_is_refused(self, transport, exact):
        rid_dr = rid(DR)
        data = snap('PLAYING', 'PLAYING')
        data['groups'] = [g for g in data['groups'] if g['id'] != DR]
        with self.assertRaises(SpeakerError):
            self.press(data, rid_dr, 'next')
        tv = snap('PLAYING', 'PLAYING')
        tv['groups'][0]['tv'] = True
        with self.assertRaises(SpeakerError):
            self.press(tv, rid_dr, 'pause')
        moved = snap('PLAYING', 'PLAYING')
        moved['groups'][0]['members'] = [DR]  # Top Deck left since the tile drew
        with self.assertRaisesMessage(SpeakerError, 'regrouped'):
            self.press(moved, rid_dr, 'pause')
        transport.assert_not_called()
        exact.assert_not_called()


@override_settings(BDH_SPEAKERS_BACKENDS=['sonos'])
class TileRegroupRoutingTests(TestCase):
    """A tile row drawn before a regroup must not reach another group (#22 review).

    Real homepage, service and Sonos routing over a fake topology; only the
    speakers' own play/pause/next are mocks. Old code sent a stale row's
    Pause/Skip to whichever group its old leader had joined.
    """

    def setUp(self):
        from django.core.cache import cache
        cache.clear()
        self.zs = household()
        self.dr, self.td, self.ht = self.zs[:3]
        for z in self.zs:
            z.play, z.pause, z.next = MagicMock(), MagicMock(), MagicMock()
        self.dr.transport = self.ht.transport = 'PLAYING'
        sonos._zones.clear()
        sonos._zones.update({z.uid: z for z in self.zs[:3]})
        sonos._zones_at = float('inf')
        # The tile is drawn from this snapshot; it stays cached (stale) below.
        from speakers import homepage
        self.rows = {r.title: r.id for r in homepage.status().rows}
        self.assertEqual(sorted(self.rows), ['Dining Room + Top Deck', 'Hot Tub'])

    def tearDown(self):
        reset()

    def press(self, title, action):
        from bdh_sdk import hooks
        from speakers.plugin import spec
        return hooks.run(spec, 'run_action', row_id=self.rows[title], action_id=action)

    def device_calls(self):
        return [(z.uid, op) for z in self.zs for op in ('play', 'pause', 'next') if getattr(z, op).called]

    def test_unchanged_groups_reach_their_own_leader(self):
        self.press('Hot Tub', 'next')
        self.press('Dining Room + Top Deck', 'pause')
        self.assertEqual(self.device_calls(), [('DR', 'pause'), ('HT', 'next')])

    def test_old_leader_now_in_another_group_is_refused(self):
        self.ht.join(self.dr)  # Hot Tub joins Dining Room; the tile still shows it on its own
        for action in ('next', 'pause'):
            with self.subTest(action=action), self.assertRaises(SpeakerError):
                self.press('Hot Tub', action)
        self.assertEqual(self.device_calls(), [])

    def test_changed_members_are_refused(self):
        self.td.unjoin()  # Dining Room still leads, but without Top Deck
        for action in ('next', 'pause'):
            with self.subTest(action=action), self.assertRaisesMessage(SpeakerError, 'regrouped'):
                self.press('Dining Room + Top Deck', action)  # live check, then the row digest
        self.assertEqual(self.device_calls(), [])

    def test_new_leader_is_refused(self):
        self.dr.unjoin()  # Top Deck now leads the old Dining Room group
        with self.assertRaisesMessage(SpeakerError, 'regrouped'):
            self.press('Dining Room + Top Deck', 'next')
        self.assertEqual(self.device_calls(), [])

    def test_recently_paused_group_can_still_play(self):
        from speakers import homepage
        self.dr.transport = 'PAUSED_PLAYBACK'
        service.invalidate()
        rows = {r.title: r for r in homepage.status().rows}
        self.assertEqual([a.id for a in rows['Dining Room + Top Deck'].actions], ['play', 'next'])
        self.press('Dining Room + Top Deck', 'play')
        self.assertEqual(self.device_calls(), [('DR', 'play')])


# ---------------------------------------------------------------- Home Assistant

GROUPABLE = 1 | 4 | 8 | 16 | 32 | 16384 | 524288
BASIC = 1 | 4 | 8 | 16384


def player(eid, name, state='paused', features=GROUPABLE, **attrs):
    return {'entity_id': eid, 'state': state,
            'attributes': {'friendly_name': name, 'supported_features': features,
                           'volume_level': 0.3, 'is_volume_muted': False, **attrs}}


class FakeHA:
    """Stands in for bdh_sdk.ha with two instances; records every service call."""

    def __init__(self, states):
        self.states = states
        self.calls = []
        self.static = {}

    def instances(self):
        return [{'id': 'lodge', 'name': 'Lodge'}, {'id': 'cabin', 'name': 'Cabin'}]

    def get_all_states(self, instance=None):
        if isinstance(self.states.get(instance), Exception):
            raise self.states[instance]
        return self.states.get(instance, [])

    def call_service(self, domain, service, entity_id=None, extra_data=None, instance=None):
        self.calls.append((instance, service, entity_id, extra_data))
        return True, None

    def get_static(self, path, instance=None):
        self.calls.append((instance, 'get_static', path, None))
        return self.static[path]


class HABase(TestCase):
    def setUp(self):
        reset()
        self.addCleanup(reset)
        self.ha = FakeHA({
            'lodge': [
                player('media_player.kitchen', 'Kitchen', 'playing', media_title='Song',
                       media_artist='Band', media_album_name='LP', volume_level=0.42,
                       group_members=['media_player.kitchen', 'media_player.den'],
                       entity_picture='/api/media_player_proxy/media_player.kitchen?token=abc',
                       app_name='Spotify'),
                player('media_player.den', 'Den', 'playing',
                       group_members=['media_player.kitchen', 'media_player.den']),
                player('media_player.tv', 'Living TV', 'on', features=BASIC, source='HDMI 1'),
                player('media_player.gone', 'Gone', 'unavailable', features=0),
                {'entity_id': 'light.kitchen', 'state': 'on', 'attributes': {}},
            ],
            'cabin': [player('media_player.kitchen', 'Cabin Kitchen', 'idle', features=BASIC)],
        })
        p = patch.multiple('speakers.backends.ha.ha', instances=self.ha.instances,
                           get_all_states=self.ha.get_all_states,
                           call_service=self.ha.call_service, get_static=self.ha.get_static)
        p.start()
        self.addCleanup(p.stop)

    def snap(self):
        return service.snapshot(force=True)


@override_settings(BDH_SPEAKERS_BACKENDS=['ha'])
class HABackendTests(HABase):
    def test_state_mapping(self):
        snap = self.snap()
        rooms = {r['uid']: r for r in snap['rooms']}
        self.assertNotIn('ha:lodge:light.kitchen', rooms)
        kitchen = rooms['ha:lodge:media_player.kitchen']
        self.assertEqual((kitchen['volume'], kitchen['muted'], kitchen['online']), (42, False, True))
        self.assertEqual(kitchen['origin'], 'Home Assistant (Lodge)')
        self.assertFalse(rooms['ha:lodge:media_player.gone']['online'])
        groups = {g['id']: g for g in snap['groups']}
        g = groups['ha:lodge:media_player.kitchen']
        self.assertEqual((g['state'], g['title'], g['artist'], g['album']), ('PLAYING', 'Song', 'Band', 'LP'))
        self.assertEqual(g['source']['name'], 'Spotify')
        self.assertTrue(g['can_pause'])
        self.assertNotIn('token', g['art'])
        self.assertTrue(g['art'].startswith(reverse('speakers_art') + '?room=ha%3Alodge%3Amedia_player.kitchen'))
        tv = groups['ha:lodge:media_player.tv']
        self.assertEqual(tv['state'], 'STOPPED')
        self.assertTrue(tv['tv'])
        self.assertFalse(tv['can_pause'])

    def test_multi_instance_ids(self):
        uids = {r['uid'] for r in self.snap()['rooms']}
        self.assertIn('ha:lodge:media_player.kitchen', uids)
        self.assertIn('ha:cabin:media_player.kitchen', uids)
        service.set_room_volume('ha:cabin:media_player.kitchen', 55)
        self.assertEqual(self.ha.calls[-1], ('cabin', 'volume_set', 'media_player.kitchen', {'volume_level': 0.55}))

    def test_grouping_only_when_supported(self):
        snap = self.snap()
        groups = {g['id']: g['members'] for g in snap['groups']}
        self.assertCountEqual(groups['ha:lodge:media_player.kitchen'],
                              ['ha:lodge:media_player.den', 'ha:lodge:media_player.kitchen'])
        self.assertEqual(groups['ha:lodge:media_player.tv'], ['ha:lodge:media_player.tv'])
        self.assertFalse({r['uid']: r for r in snap['rooms']}['ha:lodge:media_player.tv']['can_group'])
        with self.assertRaises(SpeakerError):
            service.set_rooms('ha:lodge:media_player.den',
                              ['ha:lodge:media_player.den', 'ha:lodge:media_player.tv'])
        self.assertEqual(self.ha.calls, [])

    def test_set_rooms_joins_and_unjoins(self):
        result = service.set_rooms('ha:lodge:media_player.kitchen', ['ha:lodge:media_player.kitchen'])
        self.assertEqual(result, 'ha:lodge:media_player.kitchen')
        self.assertEqual(self.ha.calls, [('lodge', 'unjoin', 'media_player.den', None)])

    def test_rooms_on_two_instances_cannot_group(self):
        with self.assertRaises(SpeakerError):
            service.set_rooms('ha:lodge:media_player.kitchen',
                              ['ha:lodge:media_player.kitchen', 'ha:cabin:media_player.kitchen'])
        self.assertEqual(self.ha.calls, [])

    def test_transport_and_tv(self):
        service.transport('ha:lodge:media_player.kitchen', 'pause')
        self.assertEqual(self.ha.calls[-1], ('lodge', 'media_pause', 'media_player.kitchen', None))
        with self.assertRaises(SpeakerError):
            service.transport('ha:lodge:media_player.tv', 'pause')
        with self.assertRaises(SpeakerError):
            service.transport('ha:cabin:media_player.kitchen', 'next')  # no NEXT_TRACK bit

    def test_one_instance_failing_keeps_the_other(self):
        from bdh_sdk.ha import HAError
        self.ha.states['cabin'] = HAError('down')
        uids = {r['uid'] for r in self.snap()['rooms']}
        self.assertIn('ha:lodge:media_player.kitchen', uids)
        self.assertNotIn('ha:cabin:media_player.kitchen', uids)

    @override_settings(BDH_SPEAKERS_SPEAKERS=['ha:lodge:media_player.den', 'DR'])
    def test_picked_rooms_and_guests(self):
        rooms = {r['uid']: r['shown'] for r in self.snap()['rooms']}
        self.assertEqual(rooms, {'ha:lodge:media_player.den': True, 'ha:lodge:media_player.kitchen': False})

    def test_choices_name_the_instance(self):
        choices = dict(service.speaker_choices())
        self.assertEqual(choices['ha:cabin:media_player.kitchen'], 'Cabin Kitchen \u00b7 Home Assistant (Cabin)')
        self.assertEqual(choices['ha:lodge:media_player.den'], 'Den \u00b7 Home Assistant (Lodge)')


@override_settings(BDH_SPEAKERS_BACKENDS=['ha'])
class HAArtTests(HABase):
    JPEG = b'\xff\xd8\xff\xe0' + b'0' * 20

    def test_art_is_proxied_and_cached(self):
        self.ha.static['/api/media_player_proxy/media_player.kitchen?token=abc'] = self.JPEG
        url = reverse('speakers_art')
        for _ in range(2):
            res = self.client.get(url, {'room': 'ha:lodge:media_player.kitchen'})
            self.assertEqual(res.status_code, 200)
            self.assertEqual(res['Content-Type'], 'image/jpeg')
            self.assertEqual(res.content, self.JPEG)
        self.assertEqual(len([c for c in self.ha.calls if c[1] == 'get_static']), 1)

    def test_svg_and_unknown_rooms_are_refused(self):
        self.ha.static['/api/media_player_proxy/media_player.kitchen?token=abc'] = b'<svg onload=alert(1)>'
        url = reverse('speakers_art')
        self.assertEqual(self.client.get(url, {'room': 'ha:lodge:media_player.kitchen'}).status_code, 404)
        self.assertEqual(self.client.get(url, {'room': 'ha:lodge:light.kitchen'}).status_code, 404)
        self.assertEqual(self.client.get(url, {'room': 'ha:lodge:media_player.nope'}).status_code, 404)
        self.assertEqual(self.client.get(url).status_code, 404)

    def test_unsafe_paths_are_not_fetched(self):
        for path in ('http://evil/x.jpg', '//evil/x', '/api/../secret', '/a\\b', 'relative.jpg',
                     '/x\nHost: evil', 'http:/x'):
            self.assertFalse(ha_backend._safe_path(path), path)
        self.assertTrue(ha_backend._safe_path('/api/media_player_proxy/media_player.x?token=a:b&cache=1'))
        self.ha.states['lodge'][0]['attributes']['entity_picture'] = '//evil/x.jpg'
        res = self.client.get(reverse('speakers_art'), {'room': 'ha:lodge:media_player.kitchen'})
        self.assertEqual(res.status_code, 404)
        self.assertEqual([c for c in self.ha.calls if c[1] == 'get_static'], [])


class MixedBackendTests(HABase):
    """Sonos and Home Assistant side by side."""

    def setUp(self):
        super().setUp()
        self.zs = household()
        sonos._zones.update({z.uid: z for z in self.zs[:3]})
        sonos._zones_at = float('inf')
        sonos._found.update({z.uid: z for z in self.zs})
        sonos._found_at = float('inf')
        self.ha.states['lodge'].append(player('media_player.dining_room', ' dining room ', 'playing'))
        p = patch('speakers.quiet.status', return_value=None)
        p.start()
        self.addCleanup(p.stop)
        p = patch('speakers.backends.sonos._discover_sonos', side_effect=lambda **kw: set(self.zs))
        p.start()
        self.addCleanup(p.stop)

    def test_sonos_rooms_seen_through_ha_are_hidden(self):
        uids = {r['uid'] for r in self.snap()['rooms']}
        self.assertIn('sonos:DR', uids)
        self.assertIn('ha:lodge:media_player.kitchen', uids)
        self.assertNotIn('ha:lodge:media_player.dining_room', uids)
        self.assertNotIn('ha:lodge:media_player.dining_room', dict(service.speaker_choices()))

    def test_mixed_group_rejected(self):
        with self.assertRaises(SpeakerError):
            service.set_rooms('sonos:DR', ['sonos:DR', 'ha:lodge:media_player.kitchen'])
        with self.assertRaises(SpeakerError):
            service.set_rooms('ha:lodge:media_player.kitchen', ['ha:lodge:media_player.kitchen', 'TD'])
        self.assertEqual(self.ha.calls, [])
        self.zs[0].unjoin.assert_not_called()
        res = self.client.post(reverse('speakers_action'),
                               json.dumps({'action': 'set_rooms', 'room': 'sonos:DR',
                                           'rooms': ['sonos:DR', 'ha:lodge:media_player.den']}),
                               content_type='application/json')
        self.assertEqual(res.status_code, 400)

    def test_unprefixed_ids_are_sonos(self):
        self.zs[2].play = MagicMock()
        service.transport('HT', 'play')
        self.zs[2].play.assert_called_once()
        self.assertEqual(self.ha.calls, [])

    @override_settings(BDH_SPEAKERS_SPEAKERS=['HT', 'sonos:TD'])
    def test_legacy_speaker_list_picks_sonos(self):
        sonos._zones_at = 0.0
        self.assertEqual(sorted(z.uid for z in sonos.zones(force=True).values()), ['HT', 'TD'])
        self.assertEqual(ha_backend.picked(), set())

    def test_ha_failure_keeps_sonos(self):
        with patch('speakers.backends.ha.HomeAssistantBackend.snapshot', side_effect=RuntimeError('boom')):
            snap = self.snap()
        self.assertTrue(snap['rooms'])
        self.assertTrue(all(r['backend'] == 'sonos' for r in snap['rooms']))

    def status_rows(self):
        from bdh_sdk import hooks
        from speakers.plugin import spec
        return {r['title']: r for r in hooks.run(spec, 'status')['rows']}

    def test_group_with_a_hidden_sonos_alias_shows_no_stepper(self):
        members = ['media_player.kitchen', 'media_player.den', 'media_player.dining_room']
        for st in self.ha.states['lodge']:
            if st['entity_id'] in members:
                st['state'] = 'playing'
                st['attributes']['group_members'] = members
        row = next(r for t, r in self.status_rows().items() if 'Kitchen' in t)
        self.assertEqual([a['id'] for a in row['actions']], ['pause', 'next'])
        self.assertNotIn('stepper', row, 'the hidden alias is in the write set but not on the tile')

    def test_group_without_an_alias_keeps_its_stepper(self):
        row = next(r for t, r in self.status_rows().items() if 'Kitchen' in t)
        self.assertIn('stepper', row)

    def test_room_picker_offers_one_system(self):
        snap = self.snap()
        self.assertEqual({r['backend'] for r in snap['rooms']}, {'sonos', 'ha'})
        for g in snap['groups']:
            self.assertEqual({m.split(':')[0] for m in g['members']}, {g['backend']})


class HubFrameLayoutTests(SimpleTestCase):
    """The app renders inside the hub's iframe, already below the hub navbar, so its
    CSS must not reserve space for that navbar (top:62px / 100vh-62px / phone 118px)
    nor scope rules under the hub's `.navbar`, which doesn't exist in the iframe."""

    def test_no_hub_navbar_offsets(self):
        import pathlib
        import re
        root = pathlib.Path(__file__).resolve().parent.parent
        self.assertTrue((root / "templates").is_dir())
        pattern = re.compile(r"top\s*:\s*(6[0-9]|118)px|100vh\s*-\s*(6[0-9]|118)px|\.navbar(?![-\w])")
        hits = []
        for path in list(root.glob("templates/**/*.html")) + list(root.glob("static/**/*.css")):
            for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if pattern.search(line):
                    hits.append(f"{path.relative_to(root)}:{n}: {line.strip()}")
        self.assertEqual(hits, [])


# ---------------------------------------------------------------- assistant tools

from bdh_sdk import ALL_MODES  # noqa: E402
from bdh_sdk.tools import ToolError  # noqa: E402

from speakers import assistant, homepage, music  # noqa: E402
from speakers.matching import Ambiguous, NoMatch, Rooms  # noqa: E402


def a_room(uid, label, floor, group=None, volume=30, name=None, **extra):
    return {'uid': f'sonos:{uid}', 'label': label, 'name': name or label, 'floor': floor,
            'group': f'sonos:{group or uid}', 'shown': True, 'volume': volume, 'muted': False,
            'online': True, 'can_group': True, 'backend': 'sonos', **extra}


def a_group(uid, members, state='STOPPED', title='', artist='', volume=30, tv=False):
    return {'id': f'sonos:{uid}', 'members': [f'sonos:{m}' for m in members], 'state': state,
            'title': title, 'artist': artist, 'album': '', 'art': '', 'volume': volume, 'tv': tv,
            'source': {'name': 'Radio'} if title else None, 'can_pause': not tv, 'backend': 'sonos'}


def lodge(**states):
    """Dining Room + Top Deck grouped, the rest alone; ``states`` sets group states."""
    rooms = [a_room('DR', 'Dining Room', 'main'), a_room('TD', 'Top Deck', 'outside_main', group='DR'),
             a_room('LD', 'Lower Deck', 'outside_lower'), a_room('HT', 'Hot Tub', 'outside_lower'),
             a_room('ME', 'Master En-suite', 'upper', name='Master Bedroom En-suite'),
             a_room('BE', 'Basement En-suite', 'lower', name='Basement Master En-suite'),
             a_room('LR', 'Living Room', 'main', volume=80)]
    groups = [a_group('DR', ['DR', 'TD']), a_group('LD', ['LD']), a_group('HT', ['HT']),
              a_group('ME', ['ME']), a_group('BE', ['BE']), a_group('LR', ['LR'], volume=80)]
    for g in groups:
        g.update(states.get(g['id'].split(':')[1], {}))
    return {'rooms': rooms, 'groups': groups, 'presets': [{'label': 'Whole Lodge', 'rooms': '*'}]}


class MatchingTests(SimpleTestCase):
    def setUp(self):
        self.rooms = Rooms([{k: r[k] for k in ('uid', 'label', 'name', 'floor')} for r in lodge()['rooms']],
                           [{'label': 'Whole Lodge', 'rooms': '*'}])

    def uids(self, text):
        return [u.split(':')[1] for u in (r['uid'] for r in self.rooms.resolve(text))]

    def test_room_floor_and_everything(self):
        self.assertEqual(self.uids('the living room speakers'), ['LR'])
        self.assertEqual(self.uids('master bedroom'), ['ME'])
        self.assertEqual(self.uids('basement'), ['BE'])
        self.assertEqual(self.uids('outside'), ['TD', 'LD', 'HT'])
        self.assertEqual(self.uids('dining room and top deck'), ['DR', 'TD'])
        self.assertEqual(len(self.uids('everywhere')), 7)
        self.assertEqual(len(self.uids('whole lodge')), 7)

    def test_plural_means_all_of_them(self):
        self.assertEqual(self.uids('the decks'), ['TD', 'LD'])

    def test_asr_slips(self):
        self.assertEqual(self.uids('hot tube'), ['HT'])
        self.assertEqual(self.uids('dinning room'), ['DR'])
        self.assertEqual(self.uids('master en suite'), ['ME'])

    def test_ambiguous_asks(self):
        with self.assertRaises(Ambiguous) as cm:
            self.rooms.resolve('the deck')
        self.assertIn('Top Deck and Lower Deck', str(cm.exception))
        with self.assertRaises(Ambiguous):
            self.rooms.resolve('master')

    def test_unknown_lists_rooms(self):
        with self.assertRaises(NoMatch) as cm:
            self.rooms.resolve('kitchen')
        self.assertIn("no speaker called 'kitchen'", str(cm.exception))
        self.assertIn('Hot Tub', str(cm.exception))


@patch('speakers.assistant.time.sleep')
@patch.object(service, 'invalidate')
class AssistantTests(TestCase):
    def setUp(self):
        from django.core.cache import cache
        cache.delete(homepage.STATE_KEY)
        self.snap = lodge()
        patcher = patch.object(service, 'snapshot', side_effect=lambda force=False: self.snap)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.calls = []
        for name in ('transport', 'set_room_volume', 'set_room_mute', 'play_item', 'ungroup'):
            p = patch.object(service, name, side_effect=lambda *a, _n=name: self.calls.append((_n, *a)))
            p.start()
            self.addCleanup(p.stop)
        p = patch.object(service, 'set_rooms', side_effect=self._set_rooms)
        p.start()
        self.addCleanup(p.stop)

    def _set_rooms(self, room, rooms):
        self.calls.append(('set_rooms', room, list(rooms)))
        return room

    def run_tool(self, tool, mode='guest', **args):
        return assistant.run_tool(tool, args, mode=mode)

    def test_tools_declared(self, *_):
        tools = {t.id: t for t in assistant.tools('guest')}
        self.assertEqual(set(tools), {'speaker_status', 'play_music', 'media_control', 'set_volume',
                                      'group_speakers'})
        for t in tools.values():
            self.assertEqual(t.modes, ALL_MODES)
            self.assertFalse(t.confirm)
            self.assertEqual(t.readonly, t.id == 'speaker_status')
        self.assertIn('Hot Tub', tools['play_music'].params['properties']['speakers']['description'])
        self.assertEqual(tools['play_music'].params['required'], ['speakers'])

    def test_status_compact(self, *_):
        self.snap = lodge(DR={'state': 'PLAYING', 'title': 'So What', 'artist': 'Miles Davis',
                              'source': {'name': 'Radio'}})
        text = self.run_tool('speaker_status')
        self.assertTrue(text.startswith('Dining Room + Top Deck: playing So What by Miles Davis (Radio), 30%.'), text)
        self.assertIn('Off: Lower Deck, Hot Tub', text)
        self.assertEqual(self.run_tool('speaker_status', speakers='living room'), 'Living Room: off, 80%.')

    def test_status_nothing_playing(self, *_):
        self.assertTrue(self.run_tool('speaker_status').startswith('Nothing is playing. The speakers are in Dining Room'))

    def test_play_favorite_on_existing_group(self, *_):
        fav = music.Item('Jazz24', 'x-sonosapi-stream:s34682?sid=254', '', 'favorite')
        with patch.object(music, 'favorites', return_value=[fav]), \
                patch.object(music, 'search_station') as search:
            text = self.run_tool('play_music', speakers='dining room and top deck', what='jazz24 radio')
        search.assert_not_called()
        self.assertEqual(self.calls, [('play_item', 'sonos:DR', fav)])
        self.assertEqual(text, 'Playing Jazz24 in the Dining Room and Top Deck.')

    def test_play_searches_tunein_and_groups_rooms(self, *_):
        found = music.station('s249973', 'Smooth Jazz')
        with patch.object(music, 'favorites', return_value=[]), \
                patch.object(music, 'search_station', return_value=found) as search:
            text = self.run_tool('play_music', speakers='hot tub, lower deck', what='some jazz music')
        search.assert_called_once_with('jazz')
        self.assertEqual(self.calls, [('set_rooms', 'sonos:LD', ['sonos:LD', 'sonos:HT']),
                                      ('play_item', 'sonos:LD', found)])
        self.assertEqual(text, 'Playing Smooth Jazz in the Lower Deck and Hot Tub.')

    def test_play_nothing_named_resumes(self, *_):
        self.snap = lodge(HT={'state': 'PAUSED_PLAYBACK', 'title': 'So What'})
        self.assertEqual(self.run_tool('play_music', speakers='hot tub'), 'Resuming So What in the Hot Tub.')
        self.assertEqual(self.calls, [('transport', 'sonos:HT', 'play')])

    @override_settings(BDH_SPEAKERS_DEFAULT_MUSIC='Bluegrass')
    def test_play_some_music_uses_default(self, *_):
        with patch.object(music, 'find', return_value=music.station('s1', 'Bluegrass Radio')) as find:
            self.run_tool('play_music', speakers='hot tub', what='some music')
        find.assert_called_once_with('Bluegrass')

    def test_play_unknown_music(self, *_):
        with patch.object(music, 'favorites', return_value=[]), \
                patch.object(music, 'search_station', return_value=None):
            with self.assertRaises(ToolError):
                self.run_tool('play_music', speakers='hot tub', what='zzz')
        self.assertEqual(self.calls, [])

    def test_play_turns_a_loud_room_down_for_guests(self, *_):
        with patch.object(music, 'find', return_value=music.station('s1', 'Jazz')):
            text = self.run_tool('play_music', speakers='living room', what='jazz')
            self.calls.clear()
            self.run_tool('play_music', mode='admin', speakers='living room', what='jazz')
        self.assertIn('turned the Living Room down to 60%', text)
        self.assertNotIn('set_room_volume', [c[0] for c in self.calls])

    def test_ambiguous_room_asks(self, *_):
        with self.assertRaises(ToolError) as cm:
            self.run_tool('play_music', speakers='the deck', what='jazz')
        self.assertIn('Top Deck and Lower Deck', str(cm.exception))

    def test_volume_capped_for_guests(self, *_):
        text = self.run_tool('set_volume', speakers='hot tub', level=90)
        self.assertEqual(self.calls, [('set_room_volume', 'sonos:HT', 60)])
        self.assertEqual(text, 'The Hot Tub is at 60%. 60% is as loud as I can set it.')
        self.calls.clear()
        self.run_tool('set_volume', mode='admin', speakers='hot tub', level=90)
        self.assertEqual(self.calls, [('set_room_volume', 'sonos:HT', 90)])

    def test_volume_up_never_lowers_a_loud_room(self, *_):
        self.assertIn('as loud as I can', self.run_tool('set_volume', speakers='living room', change='up'))
        self.assertEqual(self.calls, [])
        self.run_tool('set_volume', speakers='living room', change='down', by=5)
        self.assertEqual(self.calls, [('set_room_volume', 'sonos:LR', 75)])

    @override_settings(BDH_SPEAKERS_ASSISTANT_MAX_VOLUME=40)
    def test_volume_cap_setting(self, *_):
        self.run_tool('set_volume', speakers='hot tub', level=50)
        self.assertEqual(self.calls, [('set_room_volume', 'sonos:HT', 40)])

    def test_volume_follows_the_room_playing(self, *_):
        self.snap = lodge(DR={'state': 'PLAYING', 'title': 'x'})
        self.assertEqual(self.run_tool('set_volume', change='up'), 'The Dining Room and Top Deck are at 40%.')
        self.assertEqual(self.calls, [('set_room_volume', 'sonos:DR', 40), ('set_room_volume', 'sonos:TD', 40)])

    def test_volume_quiet_hours_hold(self, *_):
        night = {'active': True, 'limit': 25, 'end': '07:00', 'rooms': ['Hot Tub']}
        with patch('speakers.quiet.status', return_value=night), \
                patch('speakers.quiet.cap_for', side_effect=lambda names: 25 if 'Hot Tub' in names else None):
            text = self.run_tool('set_volume', speakers='hot tub', level=50)
        self.assertEqual(self.calls, [('set_room_volume', 'sonos:HT', 25)])
        self.assertIn('Quiet hours hold the Hot Tub to 25% until 07:00', text)

    def test_pause_everything_then_resume(self, *_):
        self.snap = lodge(DR={'state': 'PLAYING', 'title': 'x'}, HT={'state': 'PLAYING', 'title': 'y'},
                          LR={'state': 'PLAYING', 'title': 'TV audio', 'tv': True})
        text = self.run_tool('media_control', action='stop')
        self.assertEqual(self.calls, [('transport', 'sonos:DR', 'pause'), ('transport', 'sonos:HT', 'pause')])
        self.assertEqual(text, 'Stopped the music in the Dining Room, Top Deck and Hot Tub.')
        self.calls.clear()
        self.snap = lodge(DR={'state': 'PAUSED_PLAYBACK', 'title': 'x'}, HT={'state': 'PAUSED_PLAYBACK', 'title': 'y'},
                          BE={'state': 'PAUSED_PLAYBACK', 'title': 'old'})
        self.run_tool('media_control', action='resume')
        self.assertEqual(sorted(self.calls), [('transport', 'sonos:DR', 'play'), ('transport', 'sonos:HT', 'play')])

    def test_skip_needs_one_room_playing(self, *_):
        self.snap = lodge(DR={'state': 'PLAYING', 'title': 'x'}, HT={'state': 'PLAYING', 'title': 'y'})
        with self.assertRaises(ToolError) as cm:
            self.run_tool('media_control', action='next')
        self.assertIn('Which one?', str(cm.exception))
        self.assertEqual(self.run_tool('media_control', action='next', speakers='hot tub'),
                         'Skipped to the next track in the Hot Tub.')
        self.assertEqual(self.calls, [('transport', 'sonos:HT', 'next')])
        with self.assertRaises(ToolError) as cm:
            self.run_tool('media_control', action='next', speakers='lower deck')
        self.assertEqual(str(cm.exception), 'The Lower Deck is not playing anything.')

    def test_pause_tv_reports_why(self, *_):
        self.snap = lodge(LR={'state': 'PLAYING', 'tv': True})
        service.transport.side_effect = SpeakerError('This speaker is playing the TV')
        with self.assertRaises(ToolError) as cm:
            self.run_tool('media_control', action='pause', speakers='living room')
        self.assertIn('playing the TV', str(cm.exception))

    def test_group_join_and_separate(self, *_):
        self.snap = lodge(HT={'state': 'PLAYING', 'title': 'So What'})
        text = self.run_tool('group_speakers', action='join', speakers='lower deck with the hot tub')
        self.assertEqual(self.calls, [('set_rooms', 'sonos:HT', ['sonos:HT', 'sonos:LD'])])
        self.assertEqual(text, 'The Hot Tub and Lower Deck now play together, playing So What.')
        self.calls.clear()
        self.snap = lodge()
        self.assertEqual(self.run_tool('group_speakers', action='separate', speakers='top deck'),
                         'The Top Deck plays on its own now.')
        self.assertEqual(self.calls, [('set_rooms', 'sonos:DR', ['sonos:DR'])])

    def test_speakers_down(self, *_):
        service.snapshot.side_effect = RuntimeError('boom')
        with self.assertRaises(ToolError) as cm:
            self.run_tool('speaker_status')
        self.assertEqual(str(cm.exception), assistant.DOWN)


class MusicTests(SimpleTestCase):
    def test_station_uri_and_meta(self):
        item = music.station('s249973', 'Smooth & Jazz')
        self.assertEqual(item.uri, 'x-sonosapi-stream:s249973?sid=254&flags=8224&sn=0')
        self.assertIn('id="F00092020s249973"', item.meta)
        self.assertIn('Smooth &amp; Jazz', item.meta)

    def test_search_picks_a_station(self):
        results = [MagicMock(item_id='0fffffffp123', title='A show'),
                   MagicMock(item_id='0fffffffs249973', title='Smooth Jazz')]
        service_ = MagicMock()
        service_.search.return_value = results
        with patch.object(music, '_tunein', return_value=service_):
            self.assertEqual(music.search_station('jazz').uri.split('?')[0], 'x-sonosapi-stream:s249973')

    def test_query_drops_vague_words(self):
        self.assertEqual(music.query('some jazz music please'), 'jazz')
        self.assertEqual(music.query('some music'), '')


class SonosPlayItemTests(TestCase):
    def setUp(self):
        self.zs = household()
        sonos._zones.update({z.uid: z for z in self.zs})
        sonos._zones_at = float('inf')

    def tearDown(self):
        reset()

    def test_plays_on_the_coordinator(self):
        self.zs[0].play_uri = MagicMock()
        sonos.play_item('TD', music.station('s1', 'Jazz'))
        self.zs[0].play_uri.assert_called_once()
        self.assertEqual(self.zs[0].play_uri.call_args[0][0], 'x-sonosapi-stream:s1?sid=254&flags=8224&sn=0')

    def test_leaves_a_soundbar_on_the_tv(self):
        tv = self.zs[3]
        tv.transport = 'PLAYING'
        tv.play_uri = MagicMock()
        tv.get_current_media_info = lambda: {'uri': 'x-sonos-htastream:RINCON_1:spdif'}
        with self.assertRaises(SpeakerError):
            sonos.play_item('OF', music.station('s1', 'Jazz'))
        tv.play_uri.assert_not_called()


# ---------------------------------------------------------------- volume steps (#22)

import html as _html  # noqa: E402
import http.server  # noqa: E402
import re  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402
import types  # noqa: E402
from unittest.mock import ANY  # noqa: E402

from speakers import volume as vol  # noqa: E402

_REAL_STRICT_CAP = quiet.strict_cap_for


def wait_idle(timeout=20):
    """Wait until no volume worker is running (every pool slot is free)."""
    end = time.monotonic() + timeout
    got = 0
    try:
        while got < vol.POOL_SIZE:
            if not vol._slots.acquire(timeout=max(0.01, end - time.monotonic())):
                raise AssertionError('a volume worker is still running')
            got += 1
    finally:
        for _ in range(got):
            vol._slots.release()


class VolumeMathTests(SimpleTestCase):
    def test_up_snaps_to_the_next_five_and_stops_at_the_cap(self):
        # The quiet-hours table (cap 27).
        self.assertEqual(vol.up_target(22, 27), 25)
        self.assertEqual(vol.up_target(25, 27), 27)
        with self.assertRaisesMessage(vol.Refused, vol.AT_LIMIT):
            vol.up_target(27, 27)
        with self.assertRaisesMessage(vol.Refused, vol.AT_LIMIT):
            vol.up_target(30, 27)
        for level, want in ((37, 40), (40, 45), (98, 100), (0, 5)):
            self.assertEqual(vol.up_target(level), want)
        with self.assertRaisesMessage(vol.Refused, vol.AT_MAX):
            vol.up_target(100)

    def test_down_is_one_step_below_the_live_level(self):
        for level, want in ((40, 35), (37, 35), (25, 20), (2, 0), (5, 0), (100, 95), (99, 95)):
            self.assertEqual(vol.down_target(level), want)
        with self.assertRaisesMessage(vol.Refused, vol.AT_MIN):
            vol.down_target(0)


class VolumeFenceTests(SimpleTestCase):
    """speakers.volume.run: one step per room at a time, no queue, no timer."""

    def setUp(self):
        vol.reset()
        self.gates = []
        self.addCleanup(vol.reset)
        self.addCleanup(wait_idle)
        self.addCleanup(lambda: [g.set() for g in self.gates])

    def held(self, calls, result=None):
        gate = threading.Event()
        self.gates.append(gate)

        def work(deadline):
            calls.append(deadline)
            gate.wait(20)
            if isinstance(result, Exception):
                raise result
            return result
        return gate, work

    def finished(self, rooms):
        """Wait for the worker on ``rooms`` to have finished."""
        end = time.monotonic() + 5
        while time.monotonic() < end:
            with vol._lock:
                f = next((vol._fences[r] for r in rooms if r in vol._fences), None)
            if f is None or f.done_at is not None:
                return
            time.sleep(0.01)
        raise AssertionError('worker still running')

    @patch.object(vol, 'BUDGET', 0.2)
    def test_fence_holds_until_the_worker_finished_and_a_later_read(self):
        calls = []
        gate, work = self.held(calls)
        self.assertEqual(vol.run(['a', 'b'], work), vol.UNKNOWN)  # the hook gave up waiting
        before = time.monotonic()
        later = []
        for rooms in (['a'], ['b', 'c']):  # any fenced room, whatever the group now
            with self.assertRaisesMessage(SpeakerError, vol.WAITING):
                vol.run(rooms, lambda d: later.append(d))
        vol.note_read({'a': time.monotonic(), 'b': time.monotonic()})
        self.assertTrue(vol.fenced(['a']), 'a read while the worker runs releases nothing')
        gate.set()
        self.finished(['a'])
        vol.note_read({'a': before, 'b': before})
        self.assertTrue(vol.fenced(['a']), 'a read from before the worker finished releases nothing')
        vol.note_read({'a': time.monotonic()})
        self.assertFalse(vol.fenced(['a']))
        self.assertTrue(vol.fenced(['b']))
        vol.note_read({'b': time.monotonic()})
        self.assertIsNone(vol.run(['a', 'b'], lambda d: later.append(d)))
        self.assertEqual((len(calls), len(later)), (1, 1))

    def test_refused_drops_the_fence_at_once(self):
        def refuse(deadline):
            raise vol.Refused('no')
        with self.assertRaisesMessage(vol.Refused, 'no'):
            vol.run(['a'], refuse)
        self.finished(['a'])
        wait_idle()
        self.assertFalse(vol.fenced(['a']))

    def test_unknown_keeps_the_fence(self):
        def unknown(deadline):
            raise vol.Unknown('Volume changed on 1 of 2 speakers')
        self.assertEqual(vol.run(['a'], unknown), 'Volume changed on 1 of 2 speakers')
        self.finished(['a'])
        self.assertTrue(vol.fenced(['a']))
        with self.assertRaisesMessage(SpeakerError, vol.WAITING):
            vol.run(['a'], lambda d: None)

    @patch.object(vol, 'BUDGET', 0.1)
    def test_saturated_pool_says_busy_and_queues_nothing(self):
        calls, late = [], []
        for i in range(vol.POOL_SIZE):
            _gate, work = self.held(calls)
            self.assertEqual(vol.run([f'r{i}'], work), vol.UNKNOWN)
        with self.assertRaisesMessage(SpeakerError, vol.BUSY):
            vol.run(['other'], lambda d: late.append(d))
        self.assertFalse(vol.fenced(['other']))
        for g in self.gates:
            g.set()
        wait_idle()
        time.sleep(0.05)
        self.assertEqual((len(calls), late), (vol.POOL_SIZE, []), 'the busy tap never ran later')


class SoapStub:
    """A Sonos speaker's SOAP endpoint on a real socket, for SoCo's own services.

    ``hold[action] = (mode, seconds)``: ``silent`` (no answer, then close),
    ``late`` (answer after the wait) or ``drip`` (headers at once, then the
    body a few bytes at a time over the wait). ``on[action]`` runs when the
    request arrives (e.g. to regroup the household).
    """

    def __init__(self):
        self.volume = 40
        self.state = 'PLAYING'
        self.uri = 'x-rincon-queue:RINCON_DR#0'
        self.sent = []
        self.hold, self.on, self.fail = {}, {}, {}
        self.release = threading.Event()
        self.replied = threading.Event()
        stub = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def log_message(self, *args):
                pass

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get('Content-Length') or 0)).decode('utf-8')
                action = (self.headers.get('SOAPACTION') or '').strip('"').rsplit('#', 1)[-1]
                stub.answer(self, action, body)

        self.server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f'http://127.0.0.1:{self.server.server_address[1]}'

    def close(self):
        self.release.set()
        self.server.shutdown()
        self.server.server_close()

    def reply(self, action):
        return {
            'GetZoneGroupState': {'ZoneGroupState': topology_xml()},
            'GetTransportInfo': {'CurrentTransportState': self.state, 'CurrentTransportStatus': 'OK',
                                 'CurrentSpeed': '1'},
            'GetMediaInfo': {'NrTracks': 1, 'CurrentURI': self.uri, 'CurrentURIMetaData': ''},
            'GetGroupVolume': {'CurrentVolume': self.volume},
        }.get(action, {})

    def answer(self, h, action, body):
        self.sent.append(action)
        if action in self.on:
            self.on[action]()
        if action == 'SetGroupVolume' and action not in self.fail:
            self.volume = int(re.search(r'<DesiredVolume>(\d+)<', body).group(1))
        if action in self.fail:
            status, payload = 500, (
                '<?xml version="1.0"?><s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/">'
                '<s:Body><s:Fault><faultcode>s:Client</faultcode><faultstring>UPnPError</faultstring>'
                '<detail><UPnPError xmlns="urn:schemas-upnp-org:control-1-0">'
                f'<errorCode>{self.fail[action]}</errorCode></UPnPError></detail></s:Fault></s:Body></s:Envelope>')
        else:
            inner = ''.join(f'<{k}>{_html.escape(str(v))}</{k}>' for k, v in self.reply(action).items())
            status, payload = 200, (
                '<?xml version="1.0"?><s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
                's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/"><s:Body>'
                f'<u:{action}Response xmlns:u="urn:schemas-upnp-org:service:X:1">{inner}'
                f'</u:{action}Response></s:Body></s:Envelope>')
        data = payload.encode('utf-8')
        mode, secs = self.hold.get(action, (None, 0))
        try:
            if mode == 'silent':
                self.release.wait(secs)
                h.close_connection = True
                return
            if mode == 'late':
                self.release.wait(secs)
            h.send_response(status)
            h.send_header('Content-Type', 'text/xml; charset="utf-8"')
            h.send_header('Content-Length', str(len(data)))
            h.end_headers()
            if mode == 'drip':
                # The last byte goes out ``secs`` after the headers.
                n = max(2, min(len(data), int(secs / 0.2) + 1))
                start = time.monotonic()
                for i in range(n):
                    if i:
                        self.release.wait(max(0, start + secs * i / (n - 1) - time.monotonic()))
                    h.wfile.write(data[len(data) * i // n:len(data) * (i + 1) // n])
                    h.wfile.flush()
            else:
                h.wfile.write(data)
        except OSError:
            pass
        finally:
            if mode:
                self.replied.set()


def wire_soap(zone, stub):
    """Give ``zone`` SoCo's real SOAP services, pointed at ``stub``."""
    from soco import services as ss
    dev = types.SimpleNamespace(base_url=stub.url, ip_address='127.0.0.1')
    zone.avTransport = ss.AVTransport(dev)
    zone.groupRenderingControl = ss.GroupRenderingControl(dev)
    zone.zoneGroupTopology = ss.ZoneGroupTopology(dev)


class NoCache:
    def __getattr__(self, name):
        raise AssertionError(f'zone_group_state.{name} used on the strict path')


@override_settings(BDH_SPEAKERS_BACKENDS=['sonos'])
class SonosVolumeTests(TestCase):
    """Tile volume steps on Sonos: real SoCo SOAP calls to a stub speaker; real routing."""

    def setUp(self):
        from django.core.cache import cache
        cache.clear()
        reset()
        self.addCleanup(reset)
        self.zs = household()
        self.dr, self.td, self.ht = self.zs[:3]
        self.stub = SoapStub()
        self.addCleanup(wait_idle)
        self.addCleanup(self.stub.close)
        for z in self.zs:
            wire_soap(z, self.stub)
        sonos._zones.clear()
        sonos._zones.update({z.uid: z for z in self.zs[:3]})
        sonos._zones_at = float('inf')
        p = patch('speakers.backends.sonos.quiet.strict_cap_for', return_value=None)
        self.policy = p.start()
        self.addCleanup(p.stop)

    def step(self, direction, group='DR', members=('DR', 'TD')):
        return sonos.step_volume(group, list(members), direction, time.monotonic() + vol.BUDGET)

    def tap(self, direction, group='DR', members=('DR', 'TD')):
        """A tap as the tile sends it: through service.step_volume and the fences."""
        return service.step_volume(f'sonos:{group}', [f'sonos:{m}' for m in members], direction)

    def sets(self):
        return [a for a in self.stub.sent if a == 'SetGroupVolume']

    def test_cap_table(self):
        self.policy.return_value = 27
        for level, want in ((22, 25), (25, 27)):
            self.stub.volume = level
            self.assertIsNone(self.step(vol.UP))
            self.assertEqual(self.stub.volume, want)
        self.policy.assert_called_with(['Dining Room', 'Top Deck'], ANY)
        n = len(self.stub.sent)
        with self.assertRaisesMessage(vol.Refused, vol.AT_LIMIT):
            self.step(vol.UP)
        self.assertEqual(self.sets(), ['SetGroupVolume'] * 2, 'refused at the cap: nothing sent')
        self.assertNotIn('SetGroupVolume', self.stub.sent[n:])

    def test_down_never_reads_the_policy(self):
        self.policy.side_effect = AssertionError('policy read')
        self.stub.volume = 40
        self.assertIsNone(self.step(vol.DOWN))
        self.assertEqual(self.stub.volume, 35)
        self.policy.assert_not_called()

    def test_policy_unreadable_refuses_up_but_not_down(self):
        self.policy.side_effect = quiet.PolicyUnavailable('hub down')
        self.stub.volume = 25
        with self.assertRaisesMessage(vol.Refused, vol.NO_POLICY):
            self.step(vol.UP)
        self.assertEqual(self.sets(), [])
        self.assertIsNone(self.step(vol.DOWN))  # down never asks
        self.assertEqual(self.stub.volume, 20)

    def test_steps(self):
        for level, direction, want in ((37, vol.UP, 40), (37, vol.DOWN, 35), (40, vol.UP, 45),
                                       (40, vol.DOWN, 35), (98, vol.UP, 100), (2, vol.DOWN, 0)):
            self.stub.volume = level
            self.step(direction)
            self.assertEqual(self.stub.volume, want, (level, direction))
        self.stub.state = 'TRANSITIONING'
        self.step(vol.UP)
        self.assertEqual(self.stub.volume, 5)

    def test_refused_with_zero_sends(self):
        cases = (('state', 'PAUSED_PLAYBACK', sonos.NOT_PLAYING),
                 ('uri', 'x-sonos-htastream:RINCON_DR:spdif', sonos.ON_TV),
                 ('volume', 100, vol.AT_MAX))
        for attr, value, msg in cases:
            with self.subTest(attr=attr):
                saved = getattr(self.stub, attr)
                setattr(self.stub, attr, value)
                with self.assertRaisesMessage(vol.Refused, msg):
                    self.step(vol.UP)
                setattr(self.stub, attr, saved)
        self.stub.volume = 0
        with self.assertRaisesMessage(vol.Refused, vol.AT_MIN):
            self.step(vol.DOWN)
        self.assertEqual(self.sets(), [])

    def test_speaker_refusal_is_known_not_applied(self):
        self.stub.fail['SetGroupVolume'] = 402
        with self.assertRaises(vol.Refused):
            self.step(vol.UP)
        self.assertEqual(self.stub.volume, 40)

    def test_regrouped_before_the_tap_is_refused(self):
        self.ht.join(self.dr)
        with self.assertRaisesMessage(vol.Refused, 'regrouped'):
            self.step(vol.UP)
        self.td.unjoin()
        self.ht.unjoin()
        with self.assertRaisesMessage(vol.Refused, 'regrouped'):
            self.step(vol.UP)  # Dining Room leads again, but alone
        self.assertEqual(self.sets(), [])

    def test_regrouped_after_the_write_is_unknown(self):
        self.stub.on['SetGroupVolume'] = lambda: self.ht.join(self.dr)
        with self.assertRaisesMessage(vol.Unknown, 'regrouped'):
            self.step(vol.UP)
        self.assertEqual(self.sets(), ['SetGroupVolume'])

    def test_readback_mismatch_is_unknown(self):
        orig = self.stub.reply

        def lagging(action):
            out = orig(action)
            if action == 'GetGroupVolume' and 'SetGroupVolume' in self.stub.sent:
                out = {'CurrentVolume': 40}
            return out
        self.stub.reply = lagging
        with self.assertRaisesMessage(vol.Unknown, vol.UNKNOWN):
            self.step(vol.UP)

    def test_strict_path_never_touches_socos_topology_cache(self):
        for z in self.zs:
            z.zone_group_state = NoCache()
        self.assertIsNone(self.step(vol.UP))
        self.assertEqual(self.stub.volume, 45)

    def test_send_command_takes_a_timeout(self):
        # SoCo 0.32.5 passes timeout= to requests; the strict path relies on it.
        self.stub.hold['GetTransportInfo'] = ('silent', 10)
        start = time.monotonic()
        with self.assertRaises(Exception):
            self.dr.avTransport.send_command('GetTransportInfo', [('InstanceID', 0)], timeout=0.3)
        self.assertLess(time.monotonic() - start, 3)

    def test_silent_speaker_is_bounded_by_the_budget(self):
        self.stub.hold['GetZoneGroupState'] = ('silent', 10)
        start = time.monotonic()
        with self.assertRaisesMessage(vol.Refused, sonos.UNREACHABLE):
            self.step(vol.UP)
        self.assertLess(time.monotonic() - start, vol.BUDGET + 1)
        self.assertEqual(self.sets(), [])

    @patch.object(vol, 'BUDGET', 0.5)
    def test_dripping_write_fences_the_rooms_past_10s(self):
        self.stub.hold['SetGroupVolume'] = ('drip', 10.6)
        start = time.monotonic()
        self.assertEqual(self.tap(vol.UP), vol.UNKNOWN)  # past the hook deadline
        n = len(self.stub.sent)
        for at in (1.0, 5.0, 10.2):  # still dripping, well past 10 s
            time.sleep(max(0, start + at - time.monotonic()))
            with self.assertRaisesMessage(SpeakerError, vol.WAITING):
                self.tap(vol.UP)
            service.snapshot(force=True)  # a read while the worker runs releases nothing
        self.assertEqual(len(self.stub.sent), n, 'a later tap sent nothing')
        self.assertTrue(self.stub.replied.wait(5))
        wait_idle()
        self.assertTrue(vol.fenced(['sonos:DR']), 'finished, but not read since')
        service.snapshot(force=True)  # forced past the backend's 1.5 s cache
        self.assertFalse(vol.fenced(['sonos:DR', 'sonos:TD']))
        self.stub.hold.clear()
        self.stub.sent.clear()
        self.assertIsNone(self.tap(vol.UP))
        self.assertEqual(self.sets(), ['SetGroupVolume'], 'exactly one write')

    @patch.object(vol, 'BUDGET', 0.4)
    def test_late_answer_then_a_fresh_read(self):
        self.stub.hold['SetGroupVolume'] = ('late', 1.0)
        self.assertEqual(self.tap(vol.UP), vol.UNKNOWN)
        self.assertTrue(self.stub.replied.wait(5))
        wait_idle()
        service.snapshot(force=True)
        self.stub.hold.clear()
        self.stub.sent.clear()
        self.assertIsNone(self.tap(vol.UP))
        self.assertEqual(self.sets(), ['SetGroupVolume'])

    @patch.object(vol, 'BUDGET', 0.4)
    def test_regroup_while_fenced_is_refused(self):
        self.stub.hold['SetGroupVolume'] = ('silent', 3)
        self.assertEqual(self.tap(vol.UP), vol.UNKNOWN)
        n = len(self.stub.sent)
        self.td.unjoin()
        self.td.join(self.ht)  # Top Deck, still fenced, now plays with Hot Tub
        with self.assertRaisesMessage(SpeakerError, vol.WAITING):
            self.tap(vol.UP, 'HT', ('HT', 'TD'))
        self.assertEqual(len(self.stub.sent), n)


class TopologyTests(SimpleTestCase):
    def test_arc_with_sub_and_surrounds_is_one_room(self):
        xml = ('<ZoneGroupState><ZoneGroups><ZoneGroup Coordinator="RINCON_ARC01400" ID="RINCON_ARC01400:7">'
               '<ZoneGroupMember UUID="RINCON_ARC01400" ZoneName="Living Room" HTSatChanMapSet="x">'
               '<Satellite UUID="RINCON_SUB01400" ZoneName="Living Room" Invisible="1"/>'
               '<Satellite UUID="RINCON_SL01400" ZoneName="Living Room" Invisible="1"/>'
               '<Satellite UUID="RINCON_SR01400" ZoneName="Living Room" Invisible="1"/>'
               '</ZoneGroupMember></ZoneGroup></ZoneGroups></ZoneGroupState>')
        self.assertEqual(sonos.parse_topology(xml), {'RINCON_ARC01400': [('RINCON_ARC01400', 'Living Room')]})

    def test_unpicked_guest_stays_a_member(self):
        xml = ('<ZoneGroupState><ZoneGroups><ZoneGroup Coordinator="RINCON_DR" ID="RINCON_DR:1">'
               '<ZoneGroupMember UUID="RINCON_DR" ZoneName="Dining Room"/>'
               '<ZoneGroupMember UUID="RINCON_KIDS" ZoneName="Kids Room"/></ZoneGroup>'
               '<ZoneGroup Coordinator="RINCON_HT" ID="RINCON_HT:2">'
               '<ZoneGroupMember UUID="RINCON_HT" ZoneName="Hot Tub"/></ZoneGroup></ZoneGroups>'
               '<VanishedDevices/></ZoneGroupState>')
        self.assertEqual(sonos.parse_topology(xml), {
            'RINCON_DR': [('RINCON_DR', 'Dining Room'), ('RINCON_KIDS', 'Kids Room')],
            'RINCON_HT': [('RINCON_HT', 'Hot Tub')]})

    def test_bonded_pair_is_one_room(self):
        xml = ('<ZoneGroupState><ZoneGroups><ZoneGroup Coordinator="RINCON_L" ID="RINCON_L:3">'
               '<ZoneGroupMember UUID="RINCON_L" ZoneName="Patio" ChannelMapSet="RINCON_L:LF,LF;RINCON_R:RF,RF"/>'
               '<ZoneGroupMember UUID="RINCON_R" ZoneName="Patio" Invisible="1" '
               'ChannelMapSet="RINCON_L:LF,LF;RINCON_R:RF,RF"/></ZoneGroup></ZoneGroups></ZoneGroupState>')
        self.assertEqual(sonos.parse_topology(xml), {'RINCON_L': [('RINCON_L', 'Patio')]})


class FakeBroker:
    """The hub broker's ``ha.*`` RPC on a real socket, with v0.64.0's result shapes.

    ``service[entity]``: ``ok`` ([true, null], applied), ``ok_unapplied``
    ([true, null], not applied), ``refuse`` ([false, "HA returned 400: ..."]),
    ``timeout`` ([false, "Request failed: ... timed out"]) or ``hang``
    (no answer until released). ``readback[entity]`` overrides the level
    ``get_entity_state`` reports.
    """

    def __init__(self, states):
        self.states = states
        self.calls = []
        self.service, self.readback = {}, {}
        self.after = {}  # eid -> callable run after its volume_set (e.g. a regroup)
        self.release = threading.Event()
        broker = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def log_message(self, *args):
                pass

            def do_POST(self):
                payload = json.loads(self.rfile.read(int(self.headers.get('Content-Length') or 0)) or b'{}')
                result = broker.answer(self.path.rsplit('/', 1)[-1], payload)
                data = json.dumps({'ok': True, 'result': result}).encode()
                try:
                    self.send_response(200)
                    self.send_header('Content-Type', 'application/json')
                    self.send_header('Content-Length', str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                except OSError:
                    pass

        self.server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        from bdh_sdk import rpc
        self.ha = rpc.HABackend(rpc.Client(f'http://127.0.0.1:{self.server.server_address[1]}', 'test'))

    def close(self):
        self.release.set()
        self.server.shutdown()
        self.server.server_close()

    def entity(self, eid):
        return next(s for s in self.states if s['entity_id'] == eid)

    def answer(self, op, p):
        self.calls.append((op, p.get('entity_id')))
        if op == 'ha.instances':
            return [{'id': 'lodge', 'name': 'Lodge', 'default': True}]
        if op == 'ha.get_all_states':
            return self.states
        if op == 'ha.get_entity_state':
            st = json.loads(json.dumps(self.entity(p['entity_id'])))
            if p['entity_id'] in self.readback:
                st['attributes']['volume_level'] = self.readback[p['entity_id']]
            return st
        if op == 'ha.call_service':
            eid = p['entity_id']
            how = self.service.get(eid, 'ok')
            if how == 'hang':
                self.release.wait(10)
                return [True, None]
            if how == 'refuse':
                return [False, 'HA returned 400: {"message":"Entity not found"}']
            if how == 'timeout':
                return [False, 'Request failed: Read timed out. (read timeout=10)']
            if how == 'ok':
                self.entity(eid)['attributes']['volume_level'] = p['extra_data']['volume_level']
            if eid in self.after:
                self.after[eid]()
            return [True, None]
        raise AssertionError(op)


KITCHEN, DEN, DECK = 'media_player.kitchen', 'media_player.den', 'media_player.deck'


@override_settings(BDH_SPEAKERS_BACKENDS=['ha'])
class HAVolumeTests(TestCase):
    def setUp(self):
        reset()
        self.addCleanup(reset)
        self.addCleanup(wait_idle)

    def group(self, *levels):
        eids = [KITCHEN, DEN, DECK][:len(levels)]
        states = [player(e, e.split('.')[1].title(), 'playing', volume_level=lv, group_members=eids)
                  for e, lv in zip(eids, levels)]
        self.broker = FakeBroker(states)
        self.addCleanup(self.broker.close)
        b = self.broker.ha
        p = patch.multiple('speakers.backends.ha.ha', instances=b.instances, get_all_states=b.get_all_states,
                           call_service=b.call_service, get_entity_state=b.get_entity_state)
        p.start()
        self.addCleanup(p.stop)
        self.members = [f'ha:lodge:{e}' for e in eids]
        return eids

    def tap(self, direction=vol.UP):
        return service.step_volume(self.members[0], self.members, direction)

    def writes(self):
        return [e for op, e in self.broker.calls if op == 'ha.call_service']

    def test_every_member_confirmed(self):
        self.group(0.35, 0.35)
        self.assertIsNone(self.tap())
        self.assertEqual(self.writes(), [KITCHEN, DEN])
        self.assertEqual([self.broker.entity(e)['attributes']['volume_level'] for e in (KITCHEN, DEN)], [0.4, 0.4])

    def test_average_at_the_target_confirms_nothing(self):
        self.group(0.35, 0.35)
        self.broker.service = {KITCHEN: 'ok_unapplied', DEN: 'ok_unapplied'}
        self.broker.readback = {KITCHEN: 0.30, DEN: 0.50}  # averages 40, the target
        self.assertEqual(self.tap(), 'Volume changed on 0 of 2 speakers')
        self.assertTrue(vol.fenced(self.members))

    def test_one_refused_member(self):
        self.group(0.35, 0.35, 0.35)
        self.broker.service = {DECK: 'refuse'}
        self.assertEqual(self.tap(), 'Volume changed on 2 of 3 speakers \u2013 check Speakers')

    def test_downstream_timeout_is_unknown_and_fenced(self):
        self.group(0.35, 0.35)
        self.broker.service = {DEN: 'timeout'}
        self.assertEqual(self.tap(), 'Volume changed on 1 of 2 speakers \u2013 check Speakers')
        wait_idle()
        self.assertTrue(vol.fenced(self.members))
        with self.assertRaisesMessage(SpeakerError, vol.WAITING):
            self.tap()
        service.snapshot(force=True)
        self.assertFalse(vol.fenced(self.members))

    @patch.object(vol, 'BUDGET', 0.6)
    def test_rpc_timeout_is_unknown(self):
        self.group(0.35, 0.35)
        self.broker.service = {DEN: 'hang'}
        start = time.monotonic()
        msg = self.tap()
        self.assertLess(time.monotonic() - start, 2)
        self.assertTrue(msg.endswith('check Speakers'), msg)
        n = len(self.broker.calls)
        with self.assertRaisesMessage(SpeakerError, vol.WAITING):
            self.tap()
        self.assertEqual(len(self.broker.calls), n)

    def test_lagging_readback_is_not_confirmed(self):
        self.group(0.35, 0.35)
        self.broker.readback = {DEN: 0.35}
        self.assertEqual(self.tap(), 'Volume changed on 1 of 2 speakers')

    def test_ineligible_member_refuses_with_zero_writes(self):
        eids = self.group(0.35, 0.35)
        self.broker.entity(eids[1])['attributes']['supported_features'] = BASIC & ~4
        with self.assertRaises(vol.Refused):
            self.tap()
        self.broker.entity(eids[1])['attributes']['supported_features'] = GROUPABLE
        self.broker.entity(eids[1])['state'] = 'unavailable'
        with self.assertRaises(SpeakerError):
            self.tap()
        self.assertEqual(self.writes(), [])

    def test_regroup_between_sends_stops_before_departed_room(self):
        # Deck leaves the group right after Kitchen's write: no new send to Deck (or Den).
        self.group(0.35, 0.35, 0.35)

        def split():
            for e in (KITCHEN, DEN):
                self.broker.entity(e)['attributes']['group_members'] = [KITCHEN, DEN]
            self.broker.entity(DECK)['attributes']['group_members'] = [DECK]
        self.broker.after = {KITCHEN: split}
        msg = self.tap()
        self.assertEqual(self.writes(), [KITCHEN])
        self.assertEqual(msg, 'Volume changed on 1 of 3 speakers \u2013 regrouped, 2 not sent')

    def test_changed_members_refused(self):
        self.group(0.35, 0.35, 0.35)
        self.members = self.members[:2]  # the tile showed two; Deck has joined since
        with self.assertRaisesMessage(vol.Refused, 'regrouped'):
            self.tap()
        self.assertEqual(self.writes(), [])


def vsnap(level=40, fresh=True, state='PLAYING'):
    data = snap(state, 'PLAYING')
    data['groups'][0].update(volume=level, volume_fresh=fresh, backend='sonos')
    data['groups'][1].update(volume=10, volume_fresh=fresh, backend='ha')
    for r in data['rooms']:
        r.update(name=r['label'], online=True)
    return data


class TileStepperTests(TestCase):
    """The − / + stepper on a playing row, as the hub receives it."""

    def setUp(self):
        from django.core.cache import cache
        cache.clear()
        vol.reset()
        self.addCleanup(vol.reset)
        p = patch('speakers.homepage.quiet.cap_for', return_value=None)
        self.cap = p.start()
        self.addCleanup(p.stop)

    def wire(self, data):
        from bdh_sdk import hooks
        from speakers.plugin import spec
        with patch('speakers.homepage.service.snapshot', return_value=data):
            return hooks.run(spec, 'status')

    def row(self, data):
        return next(r for r in self.wire(data)['rows'] if r['id'] == rid(DR))

    def test_playing_row_has_pause_next_and_the_stepper(self):
        row = self.row(vsnap(40))
        self.assertEqual([a['id'] for a in row['actions']], ['pause', 'next'])
        st = row['stepper']
        self.assertEqual((st['down']['id'], st['up']['id'], st['text']), ('vol_down', 'vol_up', '40%'))
        self.assertNotIn('disabled', st['down'])
        self.assertNotIn('disabled', st['up'])

    def test_no_stepper_unless_playing_fresh_and_controllable(self):
        from speakers import homepage
        self.assertNotIn('stepper', self.row(vsnap(40, fresh=False)))
        self.assertIs(self.wire(vsnap(40, fresh=False)).get('fresh'), False)
        offline = vsnap(40)
        offline['rooms'][1]['online'] = False
        self.assertNotIn('stepper', self.row(offline))
        fixed = vsnap(40)
        fixed['rooms'][0]['can_volume'] = False
        self.assertNotIn('stepper', self.row(fixed))
        self.wire(vsnap(40))
        with patch('speakers.homepage.service.snapshot', return_value=vsnap(40)):
            homepage.status()
        row = self.row(vsnap(40, state='PAUSED_PLAYBACK'))  # recently paused: play + next, no stepper
        self.assertEqual([a['id'] for a in row['actions']], ['play', 'next'])
        self.assertNotIn('stepper', row)

    def test_limits_disable_the_buttons(self):
        self.cap.return_value = 27
        st = self.row(vsnap(27))['stepper']
        self.assertEqual((st['text'], st['up'].get('disabled'), st['down'].get('disabled')), ('Max 27%', True, None))
        st = self.row(vsnap(25))['stepper']
        self.assertEqual((st['text'], st['up'].get('disabled')), ('25%', None))
        self.cap.return_value = None
        self.assertTrue(self.row(vsnap(100))['stepper']['up']['disabled'])
        self.assertTrue(self.row(vsnap(0))['stepper']['down']['disabled'])

    def test_ha_groups_ignore_the_sonos_quiet_limit(self):
        self.cap.return_value = 5
        row = next(r for r in self.wire(vsnap(40))['rows'] if r['id'] == rid(HT))
        self.assertEqual(row['stepper']['text'], '10%')
        self.assertNotIn('disabled', row['stepper']['up'])

    def test_waiting_rooms_disable_both(self):
        with patch('speakers.homepage.vol.fenced', side_effect=lambda rooms: DR in rooms):
            st = self.row(vsnap(40))['stepper']
        self.assertEqual((st['down'].get('disabled'), st['up'].get('disabled')), (True, True))

    def press(self, data, row, action):
        from bdh_sdk import hooks
        from speakers.plugin import spec
        with patch('speakers.homepage.service.snapshot', return_value=data):
            return hooks.run(spec, 'run_action', row_id=row, action_id=action)

    @patch('speakers.homepage.service.step_volume', return_value=None)
    def test_steps_reach_the_exact_group(self, step):
        self.assertIsNone(self.press(vsnap(40), rid(DR), 'vol_down'))
        step.assert_called_once_with(DR, [DR, TD], vol.DOWN, deadline=ANY)
        step.reset_mock()
        step.return_value = 'Volume changed on 1 of 2 speakers'  # the hub shows it
        self.assertIn('1 of 2', str(self.press(vsnap(40), rid(DR), 'vol_up')))
        step.assert_called_once_with(DR, [DR, TD], vol.UP, deadline=ANY)

    @patch('speakers.homepage.service.step_volume')
    def test_unknown_or_stale_steps_are_refused(self, step):
        for row, action in ((rid(DR), 'vol_sideways'), (rid(DR), 'VOL_UP'), (rid(DR), 'volume'),
                            ('', 'vol_up'), ('', 'vol_down'), ('DR', 'vol_up'), (rid(DR, [DR]), 'vol_up')):
            with self.subTest(row=row, action=action), self.assertRaises(SpeakerError):
                self.press(vsnap(40), row, action)
        step.assert_not_called()

    def test_steppers_are_not_assistant_tools(self):
        from speakers import assistant
        ids = {t.id for mode in ('guest', 'admin', None) for t in assistant.tools(mode)}
        self.assertFalse({i for i in ids if i.startswith('vol_')}, ids)


class StrictQuietCapTests(TestCase):
    def setUp(self):
        quiet.app_state(quiet.APP_ID).delete(quiet.OVERRIDE_KEY)
        quiet.invalidate()
        env = patch.dict(os.environ, QUIET_ENV)
        env.start()
        self.addCleanup(env.stop)
        self.real = real = quiet.compute
        p = patch('speakers.quiet.compute', side_effect=lambda now=None, deadline=None, cfg=None, tz=None: real(at(23), deadline, cfg, tz))
        self.compute = p.start()
        self.addCleanup(p.stop)

    def test_cap_read_now(self):
        deadline = time.monotonic() + 2
        self.assertEqual(quiet.strict_cap_for(['Top Deck', 'Hot Tub'], deadline), 25)
        self.assertIsNone(quiet.strict_cap_for(['Top Deck', 'Dining Room'], deadline))
        self.assertEqual(self.compute.call_args.kwargs['deadline'], deadline)

    def test_lifted_means_no_cap(self):
        quiet.lift(True, now=at(23))
        self.assertIsNone(quiet.strict_cap_for(['Top Deck'], time.monotonic() + 2))

    def test_unreadable_or_late_policy_is_unavailable(self):
        self.compute.side_effect = OSError('hub down')
        with self.assertRaises(quiet.PolicyUnavailable):
            quiet.strict_cap_for(['Top Deck'], time.monotonic() + 2)
        self.compute.side_effect = None
        with self.assertRaises(quiet.PolicyUnavailable):
            quiet.strict_cap_for(['Top Deck'], time.monotonic() - 1)

    def test_lift_state_read_gets_the_deadline(self):
        state = MagicMock()
        state.get.return_value = None
        with patch('speakers.quiet.app_state', return_value=state):
            self.real(at(23), deadline=123.0)
        state.get.assert_called_once_with(quiet.OVERRIDE_KEY, deadline=123.0)


# ------------------------------------------------- review round 2 (#22, 7471190162)

class ScriptedHA(FakeHA):
    """FakeHA whose reads copy the states when they start, and can be held.

    ``hold[instance] = (gate, reached)``: the next read of that instance sets
    ``reached`` and waits for ``gate``, then returns what it copied at the start.
    """

    def __init__(self, states):
        super().__init__(states)
        self.hold, self.reads = {}, []

    def get_all_states(self, instance=None, deadline=None):
        copied = json.loads(json.dumps(self.states.get(instance, [])))
        self.reads.append(instance)
        held = self.hold.pop(instance, None)
        if held:
            held[1].set()
            held[0].wait(10)
        return copied


K_HA, D_HA = 'ha:lodge:media_player.kitchen', 'ha:lodge:media_player.den'


@override_settings(BDH_SPEAKERS_BACKENDS=['sonos'])
class SonosSendBoundaryTests(TestCase):
    setUp, step, sets = SonosVolumeTests.setUp, SonosVolumeTests.step, SonosVolumeTests.sets

    def test_regroup_during_the_policy_read_is_refused_before_the_write(self):
        def regroup(names, deadline):
            self.ht.join(self.dr)  # Hot Tub joins after the first topology read
            return None
        self.policy.side_effect = regroup
        with self.assertRaisesMessage(vol.Refused, 'regrouped'):
            self.step(vol.UP)
        self.assertEqual(self.sets(), [])

    def test_new_coordinator_with_the_same_rooms_is_refused(self):
        def handoff(names, deadline):
            for z in (self.dr, self.td):
                z.group.coordinator = self.td  # Top Deck now leads the same two rooms
            return None
        self.policy.side_effect = handoff
        with self.assertRaisesMessage(vol.Refused, 'regrouped'):
            self.step(vol.UP)
        self.assertEqual(self.sets(), [])


@override_settings(BDH_SPEAKERS_BACKENDS=['ha'])
class HAAmbiguousErrorTests(TestCase):
    setUp, group, tap = HAVolumeTests.setUp, HAVolumeTests.group, HAVolumeTests.tap

    def test_a_4xx_from_every_member_keeps_the_fence_until_a_read(self):
        self.group(0.35, 0.35)
        self.broker.service = {KITCHEN: 'refuse', DEN: 'refuse'}
        msg = self.tap()
        self.assertEqual(msg, 'Volume changed on 0 of 2 speakers \u2013 check Speakers')
        wait_idle()
        self.assertTrue(vol.fenced(self.members), 'a 4xx may still have been applied')
        n = len(self.broker.calls)
        with self.assertRaisesMessage(SpeakerError, vol.WAITING):
            self.tap()
        self.assertEqual(len(self.broker.calls), n)
        service.snapshot(force=True)  # the read back
        self.assertFalse(vol.fenced(self.members))

    def test_a_4xx_that_did_apply_is_confirmed_by_the_read_back(self):
        self.group(0.35, 0.35)
        self.broker.service = {DEN: 'refuse'}
        self.broker.readback = {DEN: 0.40}  # e.g. a proxy timed out after HA applied it
        self.assertIsNone(self.tap())


class TileBudgetTests(TestCase):
    setUp, wire, row = TileStepperTests.setUp, TileStepperTests.wire, TileStepperTests.row

    @patch.object(vol, 'BUDGET', 0.5)
    @patch('speakers.homepage.service.step_volume', return_value=None)
    def test_the_budget_starts_at_hook_entry(self, step):
        def slow(*a, **kw):
            time.sleep(0.3)
            return vsnap(40)
        start = time.monotonic()
        with patch('speakers.homepage.service.snapshot', side_effect=slow):
            from bdh_sdk import hooks
            from speakers.plugin import spec
            hooks.run(spec, 'run_action', row_id=rid(DR), action_id='vol_up')
        deadline = step.call_args.kwargs.get('deadline')
        self.assertIsNotNone(deadline, 'the step gets the deadline set at hook entry')
        self.assertLessEqual(deadline, start + 0.5 + 0.05)

    def test_no_time_left_sends_nothing(self):
        calls = []
        with self.assertRaises(vol.Refused):
            vol.run(['a'], lambda d: calls.append(d), deadline=time.monotonic() - 0.01)
        wait_idle()
        self.assertEqual(calls, [])
        self.assertFalse(vol.fenced(['a']))

    def test_above_the_cap_shows_the_real_level(self):
        self.cap.return_value = 27
        st = self.row(vsnap(30))['stepper']
        self.assertEqual((st['text'], st['up'].get('disabled'), st['down'].get('disabled')), ('Max 30%', True, None))

    def test_full_volume_without_a_cap_says_max(self):
        # A disabled + never sits next to a bare number (UX).
        self.cap.return_value = None
        st = self.row(vsnap(100))['stepper']
        self.assertEqual((st['text'], st['up'].get('disabled')), ('Max 100%', True))


class StrictQuietParseTests(TestCase):
    """quiet.strict_cap_for: values that are present must be valid; nothing is defaulted over them."""

    def setUp(self):
        quiet.app_state(quiet.APP_ID).delete(quiet.OVERRIDE_KEY)
        quiet.invalidate()
        env = patch.dict(os.environ, QUIET_ENV)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop('BDH_HUB_LOCATION', None)

    def cap(self, names=('Top Deck',), now=None):
        return quiet.strict_cap_for(list(names), time.monotonic() + 2, now=now or at(23))

    def test_valid_policy(self):
        self.assertEqual(self.cap(), 25)
        self.assertIsNone(self.cap(('Top Deck', 'Dining Room')))
        self.assertIsNone(self.cap(now=at(12)))

    def test_malformed_values_are_unavailable(self):
        bad = {'BDH_SPEAKERS_QUIET_START': ('25:00', 'ten', '22', ''),
               'BDH_SPEAKERS_QUIET_END': ('7am', '07:61'),
               'BDH_SPEAKERS_QUIET_LIMIT': ('150', '-1', 'abc', '25.5'),
               'BDH_SPEAKERS_QUIET_ENABLED': ('maybe',),
               'BDH_SPEAKERS_QUIET_ROOMS': ('["Top Deck"', '["Top Deck", 3]'),
               'BDH_HUB_LOCATION': ('{"timezone": "Mars/Olympus"}', '{"timezone": 7}', '[1]', '{bad')}
        for key, values in bad.items():
            for value in values:
                with self.subTest(key=key, value=value), patch.dict(os.environ, {key: value}):
                    with self.assertRaises(quiet.PolicyUnavailable):
                        self.cap()

    def test_the_hub_time_zone_is_used(self):
        with patch.dict(os.environ, {'BDH_HUB_LOCATION': '{"timezone": "America/Vancouver"}'}):
            self.assertIsNone(self.cap(now=at(23)), '15:00 in Vancouver: outside quiet hours')
            self.assertEqual(self.cap(now=at(7)), 25, '23:00 in Vancouver')

    def test_absent_values_take_the_defaults(self):
        for key in ('BDH_SPEAKERS_QUIET_START', 'BDH_SPEAKERS_QUIET_END', 'BDH_SPEAKERS_QUIET_LIMIT'):
            os.environ.pop(key)
        self.assertEqual(self.cap(), 25)


@override_settings(BDH_SPEAKERS_BACKENDS=['sonos'])
class SonosMalformedPolicyTests(TestCase):
    """Malformed quiet hours, read for real: Up writes nothing, Down still works."""
    step, sets = SonosVolumeTests.step, SonosVolumeTests.sets

    def setUp(self):
        SonosVolumeTests.setUp(self)
        p = patch('speakers.quiet.strict_cap_for', _REAL_STRICT_CAP)  # the real policy read
        p.start()
        self.addCleanup(p.stop)
        quiet.app_state(quiet.APP_ID).delete(quiet.OVERRIDE_KEY)
        env = patch.dict(os.environ, {**QUIET_ENV, 'BDH_SPEAKERS_QUIET_START': '25:00'})
        env.start()
        self.addCleanup(env.stop)

    def test_up_writes_nothing_down_works(self):
        self.stub.volume = 20
        with self.assertRaisesMessage(vol.Refused, vol.NO_POLICY):
            self.step(vol.UP)
        self.assertEqual(self.sets(), [])
        self.stub.volume = 20
        self.assertIsNone(self.step(vol.DOWN))
        self.assertEqual(self.sets(), ['SetGroupVolume'])
        self.assertEqual(self.stub.volume, 15)