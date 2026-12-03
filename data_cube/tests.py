"""Integration checks for the SENSE/HALO admin split."""
import csv
import io
import json
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
from unittest.mock import patch
import zipfile

from django.contrib.auth.models import User
from django.core.signals import request_finished
from django.test import Client, TestCase, override_settings
from django.urls import reverse


class SegmentationResultTests(TestCase):
    def test_digest_replay_survives_expired_artifacts_and_conflict(self):
        from hashlib import sha256

        from django.test import RequestFactory
        from PIL import Image

        from .models import SegmentationFrame
        from .segmentation_views import commit_frame

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            token = root / "token"
            token.write_text("fixture-token", encoding="utf-8")
            directory = root / "sessions" / "fixture-django" / "frames" / "0"
            (directory / "masks").mkdir(parents=True)
            source = directory / "source.jpg"
            Image.new("RGB", (2, 1), (100, 100, 100)).save(source)
            mask_bytes = io.BytesIO()
            mask = Image.new("L", (2, 1), 255)
            mask.putpixel((0, 0), 1)
            mask.save(mask_bytes, format="PNG")
            mask_sha = sha256(mask_bytes.getvalue()).hexdigest()
            mask_file = directory / "masks" / f"{mask_sha}.png"
            mask_file.write_bytes(mask_bytes.getvalue())
            manifest = json.dumps({
                "schema": 1, "model_version": "fixture", "hef_sha256": None, "mask_bit_depth": 8,
                "void_ids": [255], "classes": {"1": {"rgb": [200, 0, 0]}}, "metric_groups": {"gvi": [1]},
            }).encode()
            manifest_id = sha256(manifest).hexdigest()
            (root / "manifests").mkdir()
            (root / "manifests" / f"{manifest_id}.json").write_bytes(manifest)
            result = json.dumps({
                "session_id": "fixture-django", "frame_index": 0, "capture_utc_ns": 123,
                "qualified_capture_utc_ns": None, "timing_quality": "unqualified", "inference_ms": None,
                "class_counts": {"1": 1}, "class_ratios_json": {"1": 1.0},
                "valid_pixel_count": 1, "void_pixel_count": 1,
                "gvi": 1.0, "sky_ratio": 0.0, "bsi": 0.0, "sidewalk_ratio": 0.0, "obstacle_ratio": 0.0,
                "source_image_path": source.relative_to(root).as_posix(),
                "source_sha256": sha256(source.read_bytes()).hexdigest(),
                "mask_image_path": mask_file.relative_to(root).as_posix(), "mask_sha256": mask_sha,
                "manifest_id": manifest_id, "model_version": "fixture", "hef_sha256": None,
            }).encode()
            factory = RequestFactory()

            def post(payload, supplied="fixture-token"):
                return commit_frame(factory.post(
                    "/internal/segmentation/frames/", payload, content_type="application/json",
                    HTTP_X_SENSE_SEGMENTATION_TOKEN=supplied,
                ))

            with override_settings(SEGMENTATION_RESULT_TOKEN_FILE=token, SEGMENTATION_LIVE_ROOT=root):
                self.assertEqual(post(result, "wrong").status_code, 401)
                self.assertEqual(post(result).status_code, 201)
                self.assertEqual(post(result + b" ").status_code, 409)
                self.assertEqual(mask_file.read_bytes(), mask_bytes.getvalue())
                frame = SegmentationFrame.objects.get()
                self.client.force_login(User.objects.create_user("fixture-reviewer", is_staff=True))
                overlay_url = reverse("segmentation_artifact", args=[frame.pk, "overlay.png"])
                preview = self.client.get(reverse("segmentation_tab", args=["preview"]))
                self.assertContains(preview, overlay_url)
                overlay = self.client.get(overlay_url)
                self.assertEqual(overlay["Content-Type"], "image/png")
                self.assertIn("no-store", overlay["Cache-Control"])
                with Image.open(io.BytesIO(b"".join(overlay.streaming_content))) as image:
                    self.assertEqual(list(image.get_flattened_data()), [(150, 50, 50), (100, 100, 100)])
                download = self.client.get(reverse("segmentation_artifact", args=[frame.pk, "mask.png"]), {"download": 1})
                self.assertIn("attachment", download["Content-Disposition"])
                self.assertEqual(b"".join(download.streaming_content), mask_bytes.getvalue())
                manifest_download = self.client.get(reverse("segmentation_artifact", args=[frame.pk, "manifest.json"]))
                self.assertEqual(b"".join(manifest_download.streaming_content), manifest)
                source.unlink()
                mask_file.write_bytes(b"corrupt")
                self.assertContains(self.client.get(reverse("segmentation_artifact", args=[frame.pk, "mask.png"])),
                                    "failed verification", status_code=404)
                mask_file.unlink()
                self.assertEqual(self.client.get(overlay_url).status_code, 404)
                self.assertContains(self.client.get(reverse("segmentation_dashboard")), "Test mask")
                self.assertEqual(post(result).status_code, 200)
                self.assertEqual(post(result + b" ").status_code, 409)
                self.assertEqual(SegmentationFrame.objects.count(), 1)
                self.assertEqual(SegmentationFrame.objects.get().result_sha256, sha256(result).hexdigest())

    @override_settings(HALO_ENABLED=False)
    def test_standalone_pages_paginate_and_export_selected_session_for_staff(self):
        from .models import SegmentationFrame

        dashboard = reverse("segmentation_dashboard")
        preview = reverse("segmentation_tab", args=["preview"])
        export = reverse("segmentation_tab", args=["export"])
        csv_url = reverse("segmentation_export", args=["walk-a"])
        staff = User.objects.create_user("segmentation-staff", is_staff=True)
        participant = User.objects.create_user("segmentation-participant")
        self.client.force_login(staff)
        self.assertContains(self.client.get(dashboard), "No committed segmentation results yet")

        base = {"capture_utc_ns": 123, "timing_quality": "unqualified", "model_version": "=test",
                "valid_pixel_count": 4, "void_pixel_count": 44, "gvi": 0.75,
                "class_counts": {"1": 3, "2": 1}, "class_ratios_json": {"1": 0.75, "2": 0.25}}
        SegmentationFrame.objects.bulk_create([
            SegmentationFrame(session_id="walk-a", frame_index=index, **base) for index in range(21)
        ])
        other = SegmentationFrame.objects.create(session_id="walk-b", frame_index=99, **base)
        protected_artifact = reverse("segmentation_artifact", args=[other.pk, "source.jpg"])
        for account in (None, participant):
            self.client.logout()
            if account:
                self.client.force_login(account)
            for url in (dashboard, preview, export, csv_url, protected_artifact):
                self.assertEqual(self.client.get(url).status_code, 302)
            self.assertNotContains(self.client.get(reverse("about")), dashboard)

        self.client.force_login(staff)
        page = self.client.get(dashboard, {"session": "walk-a"})
        self.assertContains(page, "Committed frames (21)")
        self.assertContains(page, "75.0%")
        self.assertContains(page, 'aria-label="Segmentation"')
        self.assertNotContains(page, "navigator.geolocation")
        self.assertNotContains(page, protected_artifact)
        self.assertEqual(len(page.context["frame_page"]), 20)
        second = self.client.get(preview, {"session": "walk-a", "page": 2})
        self.assertEqual(second.context["frame"].frame_index, 0)
        self.assertEqual(len(second.context["frame_page"]), 1)
        self.assertEqual(self.client.get(preview, {"session": "walk-a", "frame": 99}).status_code, 404)
        self.assertContains(self.client.get(export, {"session": "walk-a"}), csv_url)
        response = self.client.get(csv_url)
        self.assertIn('filename="segmentation-walk-a.csv"', response["Content-Disposition"])
        records = list(csv.DictReader(io.StringIO(b"".join(response.streaming_content).decode())))
        self.assertEqual([row["frame_index"] for row in records], [str(index) for index in range(21)])
        self.assertEqual({row["session_id"] for row in records}, {"walk-a"})
        self.assertEqual(records[0]["model_version"], "'=test")
        self.assertEqual(json.loads(records[0]["class_counts"]), {"1": 3, "2": 1})


class PlatformNavigationTests(TestCase):
    def setUp(self):
        self.staff = User.objects.create_user('operator', password='test-password', is_staff=True)
        self.participant = User.objects.create_user('participant', password='test-password')

    @override_settings(HALO_ENABLED=True)
    def test_staff_can_open_both_sections(self):
        self.client.force_login(self.staff)
        self.assertRedirects(self.client.get(reverse('admin_home')), reverse('about'))
        about_resp = self.client.get(reverse('about'))
        self.assertContains(about_resp, 'SENSE')
        self.assertContains(about_resp, 'HALO')
        self.assertContains(about_resp, 'id="theme-toggle"')
        self.assertContains(about_resp, reverse('campaign_hub'))
        self.assertContains(about_resp, reverse('map_tab'))
        sense_ctrl = self.client.get(reverse('sense_home'))
        self.assertEqual(sense_ctrl.status_code, 200)
        self.assertContains(sense_ctrl, 'SENSE Controller')
        self.assertContains(sense_ctrl, 'Recording control')
        self.assertContains(sense_ctrl, 'id="sense-readings"')
        self.assertContains(sense_ctrl, 'id="table-surveys"')
        sense_exports = self.client.get(reverse('data_browser'))
        self.assertContains(sense_exports, reverse('sense_home') + '#sense-readings')
        self.assertContains(sense_exports, 'Export Sensor Data (CSV)')
        self.assertNotContains(sense_exports, 'id="collect-switch"')
        self.assertNotContains(sense_exports, 'id="table-surveys"')
        sys_resp = self.client.get(reverse('sense_system_status'))
        self.assertEqual(sys_resp.status_code, 200)
        self.assertIn('system', sys_resp.json())
        self.assertIn('mem_percent', sys_resp.json()['system'])
        sense_resp = self.client.get(reverse('dashboard_tab'))
        self.assertContains(sense_resp, 'sensor worker')
        self.assertContains(sense_resp, 'SENSE Controller')
        self.assertContains(sense_resp, reverse('dashboard_tab'))
        self.assertContains(sense_resp, reverse('data_browser'))
        self.assertNotContains(sense_resp, reverse('create_user'))
        self.assertContains(sense_resp, 'title="Participant Survey"')
        halo_resp = self.client.get(reverse('halo_home'))
        self.assertContains(halo_resp, 'Recording control')
        self.assertContains(halo_resp, 'HALO Controller')
        halo_dash = self.client.get(reverse('halo_dashboard'))
        self.assertContains(halo_dash, 'HALO Controller')
        self.assertContains(halo_dash, 'Sensor Dashboard')
        self.assertContains(halo_dash, 'Data &amp; Export')
        self.assertContains(self.client.get(reverse('campaign_hub')), reverse('create_user'))

    def test_sensor_snapshot_requires_staff(self):
        url = reverse('api_latest_sensors')
        with patch('data_cube.views.r') as store:
            self.assertEqual(self.client.get(url).status_code, 302)
            self.client.force_login(self.participant)
            self.assertEqual(self.client.get(url).status_code, 302)
            store.get.assert_not_called()
            self.client.force_login(self.staff)
            store.get.return_value = b'{"lat": 49.99}'
            self.assertEqual(self.client.get(url).json(), {'lat': 49.99})

    def test_gnss_post_checks_csrf_and_validates_clock_before_writing(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.staff)
        client.get(reverse('about'))
        token = client.cookies['csrftoken'].value
        url = reverse('api_update_gnss')
        payload = {'lat': 49.99, 'lon': 8.25, 'utc_time': '2026-01-01T13:00:00+01:00'}
        with patch.dict('os.environ', {'PACE_PHONE_CLOCK_SYNC': 'true'}), \
                patch('data_cube.views.r') as store, patch('data_cube.views.subprocess.run') as clock:
            self.assertEqual(client.post(url, payload, content_type='application/json').status_code, 403)
            invalid = dict(payload, utc_time='2026-01-01T12:00:00')
            self.assertEqual(client.post(url, invalid, content_type='application/json',
                                         HTTP_X_CSRFTOKEN=token).status_code, 400)
            store.set.assert_not_called()
            clock.assert_not_called()
            response = client.post(url, payload, content_type='application/json', HTTP_X_CSRFTOKEN=token)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(store.set.call_args.args[0], 'gnss_phone')
            self.assertEqual(clock.call_args.args[0], ['date', '-u', '-s', '2026-01-01 12:00:00'])

    def test_last_stop_remains_open_until_survey_is_saved(self):
        from data_cube.models import EnvironmentSurvey

        data = {}
        with patch('data_cube.views.r') as store:
            store.get.side_effect = data.get
            store.set.side_effect = lambda key, value: data.update({key: str(value).encode()})

            def delete_keys(*keys):
                for key in keys:
                    data.pop(key, None)

            store.delete.side_effect = delete_keys
            self.client.force_login(self.staff)
            self.assertEqual(self.client.post(reverse('campaign_start'), {'total_stops': 1}).status_code, 200)
            self.assertEqual(self.client.post(reverse('campaign_unlock_stop')).status_code, 200)

            self.client.force_login(self.participant)
            url = reverse('surveys_tab')
            self.assertContains(self.client.get(url), 'id="survey-form"')
            self.assertNotContains(self.client.get(url), 'This was the last survey of this campaign.')
            answers = {f'q{i}': 4 for i in range(1, 12)}
            response = self.client.post(url, answers, follow=True)
            self.assertContains(response, 'This was the last survey of this campaign.')
            self.assertNotContains(response, 'id="survey-form"')
            self.assertTrue(EnvironmentSurvey.objects.filter(user=self.participant, campaign_stop=1).exists())
            self.assertNotIn('campaign:active', data)
            self.assertNotContains(self.client.get(url + '?done=1&complete=1'),
                                   'This was the last survey of this campaign.')

    @override_settings(SENSE_HARDWARE_AVAILABLE=False)
    def test_unconfigured_sense_does_not_accept_recording_start(self):
        self.client.force_login(self.staff)
        toggle = reverse('toggle_collect_mode')
        with patch('data_cube.views.r') as store:
            store.get.return_value = b'1'
            status = self.client.get(reverse('sense_system_status')).json()
            self.assertFalse(status['recording_available'])
            self.assertTrue(status['collect_mode'])
            self.assertEqual(self.client.post(toggle, {'active': '1'}).status_code, 409)
            store.set.assert_not_called()
            self.assertFalse(self.client.post(toggle, {'active': '0'}).json()['collect_mode'])
            store.delete.assert_called_once_with('collect_mode')

    def test_export_closes_once_when_wsgi_wraps_file(self):
        from data_cube.views import _stream_temp_file

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'export.csv'
            path.write_bytes(b'id\\n1\\n')
            response = _stream_temp_file(path, lambda: 'export.csv', 'text/csv')
            file = response.file_to_stream
            # Django's WSGI handler redirects the wrapped file close to response.close.
            file.close = response.close
            with patch.object(request_finished, 'send') as finished:
                file.close()
            finished.assert_called_once()
            self.assertTrue(file.closed)
            self.assertFalse(path.exists())

    def test_campaign_hub_renders_active_state_before_polling(self):
        self.client.force_login(self.staff)
        state = {'active': True, 'current_stop': 2, 'total_stops': 4}
        with patch('data_cube.views.campaign_state', return_value=state):
            response = self.client.get(reverse('campaign_hub'))
        self.assertContains(response, 'id="current-stop">2')
        self.assertContains(response, 'id="total-stops">4')

    def test_participant_cannot_open_halo(self):
        self.client.force_login(self.participant)
        for route in ('halo_home', 'halo_dashboard', 'halo_data'):
            response = self.client.get(reverse(route))
            self.assertEqual(response.status_code, 302)
            self.assertIn('/login/', response['Location'])
        about_resp = self.client.get(reverse('about'))
        self.assertNotContains(about_resp, reverse('campaign_hub'))
        self.assertContains(about_resp, reverse('surveys_tab'))
        self.assertContains(about_resp, reverse('map_tab'))
        map_resp = self.client.get(reverse('map_tab'))
        self.assertEqual(map_resp.status_code, 200)
        self.assertNotContains(map_resp, 'btn-edit-stops')
        self.assertEqual(self.client.get(reverse('api_map_data')).status_code, 200)
        self.assertEqual(self.client.get(reverse('offline_tile', args=[14, 0, 0])).status_code, 204)
        stop_resp = self.client.post(reverse('campaign_stops'), data=json.dumps({'stops': []}), content_type='application/json')
        self.assertEqual(stop_resp.status_code, 302)
        self.assertIn('/login/', stop_resp['Location'])

    @override_settings(HALO_ENABLED=True)
    def test_halo_data_browser_and_exports(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sid = '20261126T120000.000Z-halo-1'
            sdir = root / 'incoming' / sid
            (sdir / 'frames' / 'left').mkdir(parents=True)
            (sdir / 'frames' / 'left' / 'frame_000000.jpg').write_bytes(b'\xff\xd8\xff\xd9')
            (sdir / 'capture.json').write_text(json.dumps({'started_at_utc': '2026-11-26T12:00:00Z', 'clip_duration_seconds': 10}))
            (sdir / 'sync_report.json').write_text(json.dumps({'pairs': 5, 'pairs_exceeding_stereo_skew_limit': 0, 'pairs_without_close_imu_bracket': 0}))
            (sdir / 'pairs.csv').write_text('pair_index,left_frame\n0,frame_000000.jpg\n')
            with override_settings(SENSE_DATA_DIR=root):
                self.client.force_login(self.staff)
                page = self.client.get(reverse('halo_data'))
                self.assertContains(page, sid)
                summary = self.client.get(reverse('halo_export_summary_csv'))
                self.assertEqual(summary.status_code, 200)
                self.assertIn(sid, summary.content.decode())
                artifact = self.client.get(reverse('halo_export_artifact', args=[sid, 'pairs.csv']))
                self.assertEqual(artifact.status_code, 200)
                artifact_bytes = b''.join(artifact.streaming_content)
                self.assertIn(b'pair_index', artifact_bytes)
                bad_artifact = self.client.get(reverse('halo_export_artifact', args=[sid, 'secret.txt']))
                self.assertEqual(bad_artifact.status_code, 400)
                # Unknown locally -> falls back to HALO; simulate HALO's 404 so the
                # test does not depend on a live HALO dashboard.
                from urllib.error import HTTPError
                halo_404 = HTTPError('http://halo', 404, 'Not Found', {}, io.BytesIO(b'{"error": "session not found"}'))
                with patch('data_cube.halo_views.urlopen', side_effect=halo_404), \
                     override_settings(HALO_INTERNAL_TOKEN_FILE=str(root / 'token')):
                    (root / 'token').write_text('t')
                    missing = self.client.get(reverse('halo_export_artifact', args=['missing-session', 'pairs.csv']))
                self.assertEqual(missing.status_code, 404)
                zip_resp = self.client.get(reverse('halo_export_zip', args=[sid]))
                self.assertEqual(zip_resp.status_code, 200)
                zip_bytes = b''.join(zip_resp.streaming_content)
                with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
                    names = zf.namelist()
                    self.assertIn(f'{sid}/pairs.csv', names)
                    self.assertNotIn(f'{sid}/frames/left/frame_000000.jpg', names)

    @override_settings(HALO_ENABLED=True)
    def test_halo_actions_require_post_and_csrf(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.staff)
        client.get(reverse('halo_home'))
        self.assertEqual(client.get(reverse('halo_start')).status_code, 405)
        with patch('data_cube.halo_views.control_request', return_value=(409, {'error': 'HALO is not ready'})):
            self.assertEqual(client.post(reverse('halo_start')).status_code, 403)
            token = client.cookies['csrftoken'].value
            response = client.post(reverse('halo_start'), HTTP_X_CSRFTOKEN=token)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()['error'], 'HALO is not ready')

    @override_settings(HALO_ENABLED=True)
    def test_poweroff_actions_require_post_csrf_and_staff(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.staff)
        client.get(reverse('campaign_hub'))
        token = client.cookies['csrftoken'].value
        self.assertEqual(client.get(reverse('halo_poweroff')).status_code, 405)
        self.assertEqual(client.get(reverse('campaign_poweroff')).status_code, 405)
        with patch('data_cube.halo_views.control_request', return_value=(200, {'shutting_down': True})) as mock_ctrl:
            self.assertEqual(client.post(reverse('halo_poweroff')).status_code, 403)
            response = client.post(reverse('halo_poweroff'), HTTP_X_CSRFTOKEN=token)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['shutting_down'])
        mock_ctrl.assert_called_once_with('poweroff', 'POST')
        with patch('data_cube.views._schedule_host_poweroff', return_value={'shutting_down': True, 'method': 'systemd-logind'}):
            self.assertEqual(client.post(reverse('campaign_poweroff')).status_code, 403)
            response = client.post(reverse('campaign_poweroff'), HTTP_X_CSRFTOKEN=token)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['shutting_down'])

    def test_old_login_limits_failed_attempts(self):
        from data_cube.views import r
        address = '198.51.100.42'
        key = 'login:failures:' + address
        r.delete(key)
        try:
            for _ in range(5):
                self.assertEqual(self.client.post(reverse('admin_login'),
                    {'username': 'operator', 'password': 'wrong'}, HTTP_X_REAL_IP=address).status_code, 200)
            self.assertEqual(self.client.post(reverse('admin_login'),
                {'username': 'operator', 'password': 'test-password'}, HTTP_X_REAL_IP=address).status_code, 429)
        finally:
            r.delete(key)

    def test_offline_mbtiles_serving(self):
        png_bytes = b'\x89PNG\r\n\x1a\n' + b'\x00' * 16
        with tempfile.TemporaryDirectory() as tmp:
            mbtiles = Path(tmp) / 'offline.mbtiles'
            z, x, y = 13, 4283, 2776
            tms_y = (1 << z) - 1 - y
            with closing(sqlite3.connect(str(mbtiles))) as conn:
                conn.execute('CREATE TABLE metadata (name TEXT, value TEXT)')
                conn.execute('INSERT INTO metadata VALUES (?, ?)', ('name', 'Test Mainz'))
                conn.execute('INSERT INTO metadata VALUES (?, ?)', ('center', '8.2473,49.9929,14'))
                conn.execute('CREATE TABLE tiles (zoom_level INTEGER, tile_column INTEGER, tile_row INTEGER, tile_data BLOB)')
                conn.execute('INSERT INTO tiles VALUES (?, ?, ?, ?)', (z, x, tms_y, sqlite3.Binary(png_bytes)))
                conn.commit()
            with override_settings(OFFLINE_MBTILES_PATH=mbtiles):
                self.client.force_login(self.staff)
                map_resp = self.client.get(reverse('map_tab'))
                self.assertEqual(map_resp.status_code, 200)
                self.assertContains(map_resp, '/tiles/{z}/{x}/{y}.png')
                self.assertContains(map_resp, 'Test Mainz')
                tile_resp = self.client.get(reverse('offline_tile', args=[z, x, y]))
                self.assertEqual(tile_resp.status_code, 200)
                self.assertEqual(tile_resp['Content-Type'], 'image/png')
                self.assertEqual(tile_resp.content, png_bytes)
                missing_resp = self.client.get(reverse('offline_tile', args=[z, x + 1, y]))
                self.assertEqual(missing_resp.status_code, 204)

    def test_create_participant_shows_errors_and_success(self):
        self.client.force_login(self.staff)
        bad = self.client.post(reverse('create_user'), {
            'username': 'walker01',
            'password1': '1234',
            'password2': '1234',
        })
        self.assertEqual(bad.status_code, 200)
        self.assertContains(bad, 'too short')
        good = self.client.post(reverse('create_user'), {
            'username': 'walker01',
            'password1': 'FieldWalk2026!',
            'password2': 'FieldWalk2026!',
        }, follow=True)
        self.assertEqual(good.status_code, 200)
        self.assertContains(good, 'walker01')
        self.assertContains(good, 'was created')
        created = User.objects.get(username='walker01')
        self.assertFalse(created.is_staff)

    def test_campaign_stops_and_map_data(self):
        from data_cube.views import r
        keys = (
            'campaign:planned_stops', 'campaign:recorded_stops',
            'campaign:active', 'campaign:total_stops', 'campaign:current_stop',
            'campaign:collect_mode', 'campaign:submitted_stops', 'collect_mode',
        )
        orig = {k: r.get(k) for k in keys}
        try:
            self.client.force_login(self.staff)
            save_resp = self.client.post(
                reverse('campaign_stops'),
                data=json.dumps({
                    'stops': [
                        {'lat': 49.9929, 'lon': 8.2473, 'label': 'Start Dom'},
                        {'lat': 49.9985, 'lon': 8.2711, 'label': 'Rheinpromenade'},
                    ]
                }),
                content_type='application/json',
            )
            self.assertEqual(save_resp.status_code, 200)
            self.assertEqual(len(save_resp.json()['stops']), 2)
            self.assertEqual(self.client.post(reverse('campaign_start'), {'total_stops': '2'}).status_code, 200)
            self.assertEqual(self.client.post(reverse('campaign_unlock_stop')).status_code, 200)

            self.client.force_login(self.participant)
            map_data = self.client.get(reverse('api_map_data'))
            self.assertEqual(map_data.status_code, 200)
            payload = map_data.json()
            self.assertTrue(payload['campaign']['active'])
            self.assertEqual(payload['campaign']['current_stop'], 1)
            self.assertEqual(len(payload['stops']), 2)
            self.assertEqual(payload['stops'][0]['status'], 'current')
            self.assertEqual(payload['stops'][0]['label'], 'Start Dom')
            self.assertEqual(payload['stops'][1]['status'], 'upcoming')
        finally:
            for k, val in orig.items():
                if val is None:
                    r.delete(k)
                else:
                    r.set(k, val)

    @override_settings(HALO_ENABLED=False)
    def test_halo_disabled_hides_nav_and_returns_404(self):
        self.client.force_login(self.staff)
        about_resp = self.client.get(reverse('about'))
        self.assertNotContains(about_resp, reverse('halo_home'))
        for route in ('halo_home', 'halo_dashboard', 'halo_data', 'halo_status'):
            self.assertEqual(self.client.get(reverse(route)).status_code, 404)


@override_settings(HALO_ENABLED=True)
class HaloSessionDeleteTests(TestCase):
    def setUp(self):
        self.staff = User.objects.create_user('operator', password='test-password', is_staff=True)
        self.participant = User.objects.create_user('participant', password='test-password')
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.sid = '20261203_125858_halo'
        self.session_dir = self.root / 'incoming' / self.sid
        (self.session_dir / 'frames').mkdir(parents=True)
        (self.session_dir / 'pairs.csv').write_text('pair_index\n')
        (self.root / 'metrics').mkdir()
        self.metrics = self.root / 'metrics' / f'{self.sid}.json'
        self.metrics.write_text('{}')
        self.url = reverse('halo_delete_session', args=[self.sid])

    def tearDown(self):
        self.tmp.cleanup()

    def post(self, halo_response):
        with override_settings(SENSE_DATA_DIR=self.root), \
             patch('data_cube.halo_views.control_request', return_value=halo_response) as control:
            return self.client.post(self.url), control

    def test_deletes_on_halo_then_sense(self):
        self.client.force_login(self.staff)
        response, control = self.post((200, {'deleted': True, 'id': self.sid}))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['deleted_on'], ['halo', 'sense'])
        control.assert_called_once_with(f'sessions/{self.sid}/delete', 'POST')
        self.assertFalse(self.session_dir.exists())
        self.assertFalse(self.metrics.exists())

    def test_sense_only_copy_is_deleted_when_halo_has_none(self):
        self.client.force_login(self.staff)
        response, _ = self.post((200, {'deleted': False, 'not_found': True}))
        self.assertEqual(response.json()['deleted_on'], ['sense'])
        self.assertFalse(self.session_dir.exists())

    def test_halo_refusal_or_offline_keeps_sense_copy(self):
        self.client.force_login(self.staff)
        for halo_response, status in (((409, {'error': 'Session is still extracting'}), 409),
                                      ((503, {'error': 'HALO control is unavailable'}), 503)):
            response, _ = self.post(halo_response)
            self.assertEqual(response.status_code, status)
            self.assertTrue(self.session_dir.exists())
            self.assertTrue(self.metrics.exists())
        self.assertIn('HALO must be online', response.json()['error'])

    def test_unknown_session_returns_404(self):
        self.client.force_login(self.staff)
        self.url = reverse('halo_delete_session', args=['missing-session'])
        response, _ = self.post((200, {'deleted': False, 'not_found': True}))
        self.assertEqual(response.status_code, 404)

    def test_requires_staff_and_post(self):
        response, control = self.post((200, {'deleted': True}))
        self.assertEqual(response.status_code, 302)
        self.client.force_login(self.participant)
        response, control = self.post((200, {'deleted': True}))
        self.assertEqual(response.status_code, 302)
        control.assert_not_called()
        self.client.force_login(self.staff)
        with override_settings(SENSE_DATA_DIR=self.root):
            self.assertEqual(self.client.get(self.url).status_code, 405)
        self.assertTrue(self.session_dir.exists())
