"""A speaker renamed in Home Assistant stays in its chime.

Local registry files and fake HA inventories only: no network, Protect or audio.
"""
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import products
from registry import ChimeRegistry
from runtime import NativeWorker
import server
import speakers

OLD, NEW, OTHER = 'media_player.dining_area', 'media_player.living_room_left', 'media_player.living_room_2'
DEVICE, OTHER_DEVICE = 'a' * 32, 'b' * 32


def speaker(entity, device, *, integration='sonos', name=None, state='idle', **extra):
    row = dict(entity_id=entity, device_id=device, name=name or entity.split('.', 1)[1].replace('_', ' ').title(),
               state=state, features=1049092, integration=integration, manufacturer='Sonos', model='Play:1')
    return {**row, **extra}


def inventory(*rows):
    return speakers.discover(Mock(return_value=list(rows)), include_excluded=True)


class RegistryRenameTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.registry = ChimeRegistry(self.temp.name)
        before = inventory(speaker(OTHER, OTHER_DEVICE), speaker(OLD, DEVICE))
        self.key = self.registry.transfer(OTHER, None, before)[0]['key']
        self.registry.transfer(OLD, self.key, before)

    def tearDown(self):
        self.temp.cleanup()

    def chime(self, registry=None):
        return next(e for e in (registry or self.registry).snapshot() if e['key'] == self.key)

    def test_renamed_member_is_replaced_in_place_and_saved(self):
        renames = self.registry.follow_renames(inventory(speaker(OTHER, OTHER_DEVICE), speaker(NEW, DEVICE)))
        self.assertEqual(renames, [(OLD, NEW)])
        for registry in (self.registry, ChimeRegistry(self.temp.name)):
            chime = self.chime(registry)
            self.assertEqual(chime['key'], self.key)
            self.assertEqual(chime['members'], [OTHER, NEW])
            self.assertEqual(chime['member_device_ids'], {OTHER: OTHER_DEVICE, NEW: DEVICE})
            self.assertEqual(chime['member_platforms'], {OTHER: 'sonos', NEW: 'sonos'})
            self.assertEqual(chime['playback_entity'], OTHER)

    def test_renamed_first_member_becomes_the_playback_entity(self):
        with tempfile.TemporaryDirectory() as directory:
            registry = ChimeRegistry(directory)
            registry.transfer(OLD, None, inventory(speaker(OLD, DEVICE)))
            registry.follow_renames(inventory(speaker(NEW, DEVICE)))
            chime = next(e for e in registry.snapshot() if e['active'])
            self.assertEqual((chime['entity_id'], chime['playback_entity'], chime['members']), (NEW, NEW, [NEW]))

    def test_uncertain_cases_are_left_to_the_user(self):
        cases = {
            'old ID still exists (no longer offered)': [speaker(OLD, DEVICE, manufacturer='Apple', model='Apple TV 4K'), speaker(NEW, DEVICE)],
            'two media players on the device': [speaker(NEW, DEVICE), speaker('media_player.zone_2', DEVICE)],
            'other integration on the device': [speaker(NEW, DEVICE, integration='dlna_dmr')],
            'not offered as a chime speaker': [speaker(NEW, DEVICE, manufacturer='Apple', model='HomePod mini')],
            'nothing on the device': [speaker(NEW, OTHER_DEVICE.replace('b', 'c'))],
            'HA returned no speakers': [],
        }
        before = self.chime()
        for name, rows in cases.items():
            with self.subTest(name):
                self.assertEqual(self.registry.follow_renames(inventory(speaker(OTHER, OTHER_DEVICE), *rows) if rows else []), [])
                self.assertEqual(self.chime(), before)

    def test_speaker_already_in_another_chime_is_not_taken(self):
        rows = inventory(speaker(OTHER, OTHER_DEVICE), speaker(OLD, DEVICE), speaker('media_player.office', 'd' * 32))
        office = self.registry.transfer('media_player.office', None, rows)
        office_key = next(e['key'] for e in office if e['active'] and e['members'] == ['media_player.office'])
        # The office speaker now lands on DEVICE: it is claimed by its own chime.
        renamed = inventory(speaker(OTHER, OTHER_DEVICE), speaker('media_player.office', DEVICE))
        self.assertEqual(self.registry.follow_renames(renamed), [])
        self.assertEqual(self.chime()['members'], [OTHER, OLD])
        self.assertEqual(next(e for e in self.registry.snapshot() if e['key'] == office_key)['members'], ['media_player.office'])

    def test_chime_waiting_for_removal_is_not_changed(self):
        self.registry.request_removal(self.key)
        self.assertEqual(self.registry.follow_renames(inventory(speaker(OTHER, OTHER_DEVICE), speaker(NEW, DEVICE))), [])
        self.assertIn(OLD, self.chime()['members'])

    def test_member_without_saved_device_or_platform_is_not_guessed(self):
        for field in ('member_device_ids', 'member_platforms'):
            with self.subTest(field=field):
                entry = next(e for e in self.registry.entries if e['key'] == self.key)
                saved = dict(entry[field]); entry[field] = {**saved, OLD: ''}
                self.assertEqual(self.registry.follow_renames(inventory(speaker(OTHER, OTHER_DEVICE), speaker(NEW, DEVICE))), [])
                self.assertEqual(self.chime()['members'], [OTHER, OLD])
                entry[field] = saved


class RefreshInventoryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.directory = Path(self.temp.name)
        self.worker = NativeWorker()
        self.worker.registry = ChimeRegistry(self.directory)
        before = inventory(speaker(OTHER, OTHER_DEVICE), speaker(OLD, DEVICE))
        self.key = self.worker.registry.transfer(OTHER, None, before)[0]['key']
        self.worker.registry.transfer(OLD, self.key, before)
        self.links = patch.object(products, 'LINKS_PATH', self.directory / 'product-links.json')
        self.links.start()

    def tearDown(self):
        self.links.stop()
        self.temp.cleanup()

    def test_rename_updates_chime_selection_name_and_chosen_artwork(self):
        products._write({OLD: {'source': DEVICE, 'product': 'e' * 32}})
        with patch('builtins.print') as log:
            rows, selected = self.worker.refresh_inventory(
                inventory(speaker(OTHER, OTHER_DEVICE, name='Living Room'), speaker(NEW, DEVICE, name='Living Room left')))
        chime = next(e for e in self.worker.registry.snapshot() if e['key'] == self.key)
        self.assertEqual(chime['members'], [OTHER, NEW])
        self.assertEqual(chime['name'], 'Living Room + Living Room left')
        self.assertTrue(chime['speaker_available'])
        self.assertEqual(selected, [OTHER, NEW])
        self.assertNotIn(OLD, [r['entity_id'] for r in rows])
        self.assertEqual(json.loads((self.directory / 'speakers.json').read_text())['entities'], [OTHER, NEW])
        self.assertEqual(products.read_links(), {NEW: {'source': DEVICE, 'product': 'e' * 32}})
        self.assertIn('is now ' + NEW, ' '.join(str(c.args[0]) for c in log.call_args_list))

    def test_missing_member_keeps_its_saved_device_for_volume_and_delay(self):
        rows, _ = self.worker.refresh_inventory(inventory(speaker(OTHER, OTHER_DEVICE)))
        missing = next(r for r in rows if r['entity_id'] == OLD)
        self.assertFalse(missing['available'])
        self.assertEqual(missing['ha_device_id'], DEVICE)

    def test_paired_apple_tv_alone_in_a_chime_stays_connected_on_background_refresh(self):
        with tempfile.TemporaryDirectory() as directory:
            worker = NativeWorker(); worker.registry = ChimeRegistry(directory)
            tv = speaker('media_player.apple_tv', DEVICE, integration='apple_tv', manufacturer='Apple', model='Apple TV 4K')
            worker.registry.transfer('media_player.apple_tv', None, [dict(r, excluded=False) for r in inventory(tv)])
            for _ in range(2):
                worker.refresh_inventory(inventory(tv))
                chime = next(e for e in worker.registry.snapshot() if e['active'])
                self.assertTrue(chime['speaker_available'])


class SpeakerRouteTests(unittest.TestCase):
    def test_speaker_list_shows_the_renamed_member_in_its_chime(self):
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(products, 'LINKS_PATH', Path(directory) / 'product-links.json'):
            registry = ChimeRegistry(directory)
            before = inventory(speaker(OTHER, OTHER_DEVICE), speaker(OLD, DEVICE))
            key = registry.transfer(OTHER, None, before)[0]['key']
            registry.transfer(OLD, key, before)
            after = inventory(speaker(OTHER, OTHER_DEVICE), speaker(NEW, DEVICE))
            handler = server.Handler.__new__(server.Handler)
            handler.path = '/api/speakers'; handler.client_address = ('172.30.32.2', 1); handler.respond = Mock()
            with patch.object(server.NATIVE, 'registry', registry), \
                    patch.object(server.speakers, 'discover', side_effect=lambda **k: [dict(r) for r in after]), \
                    patch('builtins.print'):
                handler.do_GET()
        status, payload = handler.respond.call_args.args
        self.assertEqual(status, 200)
        self.assertEqual(payload['selected'], [OTHER, NEW])
        self.assertEqual(next(c for c in payload['chimes'] if c['key'] == key)['members'], [OTHER, NEW])
        self.assertEqual(sorted(s['entity_id'] for s in payload['speakers']), sorted([OTHER, NEW]))


if __name__ == '__main__':
    unittest.main()
