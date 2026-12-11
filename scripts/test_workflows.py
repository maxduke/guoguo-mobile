from pathlib import Path
import base64
import os
import re
import stat
import subprocess
import sys
import tempfile
import textwrap
import unittest


WORKFLOWS = Path(__file__).resolve().parents[1] / '.github/workflows'


def job(workflow, name):
    match = re.search(rf'^  {name}:\n(.*?)(?=^  \S|\Z)', workflow, re.M | re.S)
    if match is None:
        raise AssertionError(f'Missing job: {name}')
    return match.group(1)


class WorkflowTest(unittest.TestCase):
    def setUp(self):
        self.ci = (WORKFLOWS / 'ci.yml').read_text()
        self.release = (WORKFLOWS / 'release.yml').read_text()
        self.source_check = (WORKFLOWS / 'source-check.yml').read_text()
        self.ios_build = (WORKFLOWS.parent / 'actions/build-ios/action.yml').read_text()

    def test_release_reuses_required_checks_and_shared_ios_build(self):
        self.assertIn('  workflow_call:\n    inputs:\n      checks-only:\n'
                      '        type: boolean\n        default: false\n', self.ci)
        self.assertIn('  workflow_dispatch:\n    inputs:\n      upload-artifacts:\n', self.ci)
        checks = job(self.release, 'checks')
        self.assertIn('uses: ./.github/workflows/ci.yml', checks)
        self.assertIn('checks-only: true', checks)
        self.assertIn('if: ${{ !inputs.checks-only }}', job(self.ci, 'ios'))
        self.assertIn('if: ${{ !inputs.checks-only }}', job(self.ci, 'android'))
        self.assertIn('needs: checks', job(self.ci, 'ios'))
        self.assertIn('python3 -m unittest discover', job(self.ci, 'checks'))
        for workflow in (self.ci, self.release):
            self.assertIn('uses: ./.github/actions/build-ios', workflow)
        self.assertIn('flutter build ios --release --no-codesign', self.ios_build)
        self.assertNotIn('continue-on-error:', self.ios_build)

    def test_only_development_download_is_optional_after_verified_build(self):
        ci_header = self.ci.split('jobs:\n', 1)[0]
        self.assertIn("  workflow_dispatch:\n    inputs:\n      upload-artifacts:\n"
                      "        description: 'Upload development iOS IPA and Android test APK artifacts (1-day retention)'\n"
                      "        type: boolean\n        default: false\n", ci_header)
        self.assertIn("      android-abi:\n"
                      "        description: 'Android ABI artifact(s) to upload when upload-artifacts is enabled (all ABIs are always built and verified)'\n"
                      "        type: choice\n        default: all\n        options:\n"
                      "          - all\n          - arm64-v8a\n          - armeabi-v7a\n          - x86_64\n", ci_header)
        self.assertIn("      upload-artifacts:\n"
                      "        description: 'Upload development iOS IPA and Android test APK artifacts (1-day retention)'\n"
                      "        type: boolean\n        default: false\n"
                      "      android-abi:\n"
                      "        description: 'Android ABI artifact(s) to upload when upload-artifacts is enabled (all ABIs are always built and verified)'\n"
                      "        type: string\n        default: all\n", ci_header)
        ios = job(self.ci, 'ios')
        before_upload, upload = ios.split('      - uses: actions/upload-artifact@v4\n')
        self.assertIn('uses: ./.github/actions/build-ios', before_upload)
        self.assertNotIn('continue-on-error:', before_upload)
        self.assertNotIn('upload-artifacts', before_upload)
        self.assertNotIn("if: github.event_name != 'pull_request'", upload)
        self.assertIn('        if: inputs.upload-artifacts == true\n', upload)
        self.assertIn('continue-on-error: true', upload)
        self.assertIn('if-no-files-found: error', upload)
        self.assertIn('compression-level: 0', upload)
        self.assertIn('retention-days: 1', upload)
        self.assertNotIn('retention-days: 7', upload)
        self.assertIn("if: steps.development-artifact.outcome == 'failure'", upload)
        package = self.ios_build.index('python3 scripts/release.py package')
        verify = self.ios_build.index('python3 scripts/release.py verify --artifacts build/release')
        self.assertLess(package, verify)

    def test_release_builds_verifies_and_uploads_in_the_same_job(self):
        publish = job(self.release, 'release')
        self.assertIn("if: startsWith(github.ref, 'refs/tags/v')\n    needs: checks\n", publish)
        self.assertIn('runs-on: macos-15', publish)
        build = publish.index('uses: ./.github/actions/build-ios')
        self.assertLess(build, publish.index('gh release upload'))
        self.assertIn('gh release upload "$RELEASE_TAG" build/release/*', publish)
        self.assertNotIn('actions/download-artifact', self.release)
        self.assertNotIn('actions/upload-artifact', self.release)
        self.assertNotIn('gh run ', self.release)
        self.assertNotIn('run-id:', self.release)
        self.assertIn("if: always() && vars.ANDROID_RELEASE_ENABLED == 'true'", publish)
        self.assertNotIn('continue-on-error:', self.release)

    def test_tag_builds_are_not_cancelled_by_regular_ci(self):
        ci_header = self.ci.split('jobs:\n', 1)[0]
        release_header = self.release.split('jobs:\n', 1)[0]
        self.assertIn('group: ci-${{ github.workflow }}-${{ github.ref }}', ci_header)
        self.assertIn("cancel-in-progress: ${{ !startsWith(github.ref, 'refs/tags/') }}", ci_header)
        self.assertIn('group: release-${{ github.ref }}', release_header)
        self.assertIn('cancel-in-progress: false', release_header)

    def test_publication_retains_draft_and_immutable_release_guards(self):
        publish = job(self.release, 'release')
        self.assertIn('Refusing to overwrite a published release', publish)
        self.assertIn('--verify-tag --draft', publish)
        self.assertLess(publish.index('gh release upload'), publish.index('--draft=false'))
        self.assertNotIn('contents: write', self.ci)
        self.assertNotIn('contents: write', job(self.release, 'checks'))
        self.assertNotIn('gh release ', self.ci)

    def test_ios_source_shares_the_existing_guarded_release_upload(self):
        publish = job(self.release, 'release')
        source = publish.index('python3 scripts/ios_source.py')
        self.assertLess(publish.index('Refusing to overwrite a published release'), source)
        self.assertLess(source, publish.index('gh release upload'))
        self.assertLess(publish.index('gh release upload'), publish.index('--draft=false'))
        self.assertNotIn('IOS_SOURCE_TOKEN', self.release)
        self.assertFalse((WORKFLOWS / 'ios-source.yml').exists())

    def test_android_builds_are_required_and_only_download_storage_is_optional(self):
        android = job(self.ci, 'android')
        self.assertIn('needs: checks', android)
        build, upload = android.split('      - uses: actions/upload-artifact@v4\n', 1)
        self.assertIn('uses: ./.github/actions/build-android', build)
        self.assertNotIn('continue-on-error:', build)
        self.assertNotIn('upload-artifacts', build)
        self.assertNotIn('android-abi', build)
        self.assertIn('continue-on-error: true', upload)
        self.assertNotIn('retention-days: 7', upload)
        self.assertIn("if: steps.android-arm32.outcome == 'failure' || steps.android-arm64.outcome == 'failure' || steps.android-x64.outcome == 'failure'", upload)
        for abi in ('armeabi-v7a', 'arm64-v8a', 'x86_64'):
            self.assertIn(f"if: inputs.upload-artifacts == true && (inputs.android-abi == '' || inputs.android-abi == 'all' || inputs.android-abi == '{abi}')\n", upload)
            self.assertIn(f'name: Guoguo-Android-test-{abi}\n', upload)
            self.assertIn(f'build/android-package/*-android-{abi}-test.apk\n', upload)
            self.assertIn(f'build/android-package/build-info-android-{abi}.json\n', upload)
            self.assertIn(f'build/android-package/SHA256SUMS-android-{abi}\n', upload)
        self.assertEqual(upload.count('retention-days: 1'), 3)
        self.assertEqual(upload.count('if-no-files-found: error'), 3)
        self.assertEqual(upload.count('compression-level: 0'), 3)
        release = job(self.release, 'release')
        self.assertLess(release.index('uses: ./.github/actions/build-android'), release.index('gh release upload'))
        self.assertIn('mode: release', release)
        self.assertIn('secrets.ANDROID_KEYSTORE_BASE64', release)
        self.assertIn('vars.ANDROID_CERTIFICATE_SHA256', release)

    @staticmethod
    def _eval_inputs_expr(expr, inputs):
        cleaned = expr.strip()
        if cleaned.startswith('${{') and cleaned.endswith('}}'):
            cleaned = cleaned[3:-2].strip()
        python_expr = (
            cleaned
            .replace('&&', ' and ')
            .replace('||', ' or ')
            .replace('true', 'True')
            .replace('false', 'False')
        )
        python_expr = re.sub(r'!([A-Za-z_])', r'not \1', python_expr)
        python_expr = re.sub(r'\binputs\.([A-Za-z0-9_-]+)', lambda m: 'inputs.' + m.group(1).replace('-', '_'), python_expr)

        class Inputs(dict):
            def __getattr__(self, name):
                return self.get(name.replace('_', '-'), self.get(name, ''))

        env_inputs = Inputs({
            'checks-only': inputs.get('checks-only', False),
            'upload-artifacts': inputs.get('upload-artifacts', False),
            'android-abi': inputs.get('android-abi', ''),
        })
        return bool(eval(python_expr, {'__builtins__': {}}, {'inputs': env_inputs}))

    def test_ci_artifact_trigger_and_outcome_matrix(self):
        eval_expr = self._eval_inputs_expr

        ios = job(self.ci, 'ios')
        android = job(self.ci, 'android')
        ios_job_if = re.search(r'^    if: (.+)$', ios, re.M).group(1)
        android_job_if = re.search(r'^    if: (.+)$', android, re.M).group(1)
        ios_upload_if = re.search(r'id: development-artifact\n        if: (.+)$', ios, re.M).group(1)
        android_upload_ifs = {
            abi: re.search(rf'id: {step_id}\n        if: (.+)$', android, re.M).group(1)
            for step_id, abi in (
                ('android-arm32', 'armeabi-v7a'),
                ('android-arm64', 'arm64-v8a'),
                ('android-x64', 'x86_64'),
            )
        }

        cases = [
            # (label, inputs, expect_builds, expect_ios_upload, expect_android_uploads)
            ('pull_request', {}, True, False, set()),
            ('push_main', {}, True, False, set()),
            ('dispatch_default', {'upload-artifacts': False, 'android-abi': 'all'}, True, False, set()),
            ('dispatch_all', {'upload-artifacts': True, 'android-abi': 'all'}, True, True, {'armeabi-v7a', 'arm64-v8a', 'x86_64'}),
            ('dispatch_arm64', {'upload-artifacts': True, 'android-abi': 'arm64-v8a'}, True, True, {'arm64-v8a'}),
            ('dispatch_arm32', {'upload-artifacts': True, 'android-abi': 'armeabi-v7a'}, True, True, {'armeabi-v7a'}),
            ('dispatch_x64', {'upload-artifacts': True, 'android-abi': 'x86_64'}, True, True, {'x86_64'}),
            ('workflow_call_checks_only', {'checks-only': True}, False, False, set()),
            ('workflow_call_default', {'checks-only': False, 'upload-artifacts': False}, True, False, set()),
            ('workflow_call_upload_empty_abi', {'checks-only': False, 'upload-artifacts': True, 'android-abi': ''}, True, True, {'armeabi-v7a', 'arm64-v8a', 'x86_64'}),
            ('workflow_call_upload_single_abi', {'checks-only': False, 'upload-artifacts': True, 'android-abi': 'arm64-v8a'}, True, True, {'arm64-v8a'}),
        ]
        for label, inputs, expect_builds, expect_ios, expect_android in cases:
            with self.subTest(case=label):
                self.assertEqual(eval_expr(ios_job_if, inputs), expect_builds)
                self.assertEqual(eval_expr(android_job_if, inputs), expect_builds)
                if expect_builds:
                    self.assertEqual(eval_expr(ios_upload_if, inputs), expect_ios)
                    actual_android = {
                        abi for abi, expr in android_upload_ifs.items()
                        if eval_expr(expr, inputs)
                    }
                    self.assertEqual(actual_android, expect_android)

        ios_report_if = re.search(r'name: Report unavailable development download\n        if: (.+)$', ios, re.M).group(1)
        android_report_if = re.search(r'name: Report unavailable development APK\n        if: (.+)$', android, re.M).group(1)

        def eval_report(expr, outcomes):
            python_expr = expr.strip().replace('&&', ' and ').replace('||', ' or ')
            python_expr = re.sub(r'\bsteps\.([A-Za-z0-9_-]+)', lambda m: 'steps.' + m.group(1).replace('-', '_'), python_expr)

            class Steps(dict):
                def __getattr__(self, name):
                    val = self.get(name.replace('_', '-'), self.get(name, 'skipped'))
                    return type('Outcome', (), {'outcome': val})()

            return bool(eval(python_expr, {'__builtins__': {}}, {'steps': Steps(outcomes)}))

        self.assertFalse(eval_report(ios_report_if, {'development-artifact': 'skipped'}))
        self.assertFalse(eval_report(ios_report_if, {'development-artifact': 'success'}))
        self.assertTrue(eval_report(ios_report_if, {'development-artifact': 'failure'}))

        self.assertFalse(eval_report(android_report_if, {'android-arm32': 'skipped', 'android-arm64': 'skipped', 'android-x64': 'skipped'}))
        self.assertFalse(eval_report(android_report_if, {'android-arm32': 'skipped', 'android-arm64': 'success', 'android-x64': 'skipped'}))
        self.assertTrue(eval_report(android_report_if, {'android-arm32': 'skipped', 'android-arm64': 'failure', 'android-x64': 'skipped'}))

    def test_android_abi_input_validation_fails_fast_when_uploads_enabled(self):
        checks = job(self.ci, 'checks')
        ios = job(self.ci, 'ios')
        android = job(self.ci, 'android')
        self.assertIn('needs: checks', ios)
        self.assertIn('needs: checks', android)

        match = re.search(
            r"^      - name: Validate artifact upload inputs\n"
            r"        if: ([^\n]+)\n"
            r"        shell: bash\n"
            r"        env:\n"
            r"          ANDROID_ABI: \$\{\{ inputs\.android-abi \}\}\n"
            r"        run: \|\n((?:          [^\n]*\n)+)",
            checks,
            re.M,
        )
        self.assertIsNotNone(match)
        self.assertLess(match.start(), checks.index('uses: actions/checkout@v4'))

        if_expr, raw_script = match.groups()
        script = textwrap.dedent(raw_script)
        self.assertNotIn('${{', script)

        for label, inputs, expected in (
            ('pull_request_or_push', {}, False),
            ('uploads_disabled_invalid_abi', {'upload-artifacts': False, 'android-abi': 'arm64'}, False),
            ('checks_only_invalid_abi', {'checks-only': True, 'upload-artifacts': True, 'android-abi': 'arm64'}, False),
            ('uploads_enabled', {'checks-only': False, 'upload-artifacts': True, 'android-abi': 'arm64'}, True),
        ):
            with self.subTest(condition=label):
                self.assertEqual(self._eval_inputs_expr(if_expr, inputs), expected)

        for abi in ('', 'all', 'armeabi-v7a', 'arm64-v8a', 'x86_64'):
            with self.subTest(valid_abi=abi):
                result = subprocess.run(
                    ['bash', '-euo', 'pipefail', '-c', script],
                    capture_output=True,
                    text=True,
                    env={**os.environ, 'ANDROID_ABI': abi},
                )
                self.assertEqual(result.returncode, 0, result.stderr)

        for abi in ('arm64', 'armv7', 'x86', 'ALL', 'arm64-v8a,x86_64', ' arm64-v8a '):
            with self.subTest(invalid_abi=abi):
                result = subprocess.run(
                    ['bash', '-euo', 'pipefail', '-c', script],
                    capture_output=True,
                    text=True,
                    env={**os.environ, 'ANDROID_ABI': abi},
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('::error::', result.stdout)
                self.assertIn(abi, result.stdout)
                self.assertIn('all, arm64-v8a, armeabi-v7a, x86_64', result.stdout)

    def test_source_check_workflow_is_preserved(self):
        self.assertIn("cron: '23 2 * * *'", self.source_check)
        self.assertIn('name: Source-check-report', self.source_check)
        self.assertIn('path: native/core/source-check.json', self.source_check)
        self.assertIn('continue-on-error: true', self.source_check)
        self.assertIn('retention-days: 7', self.source_check)
        self.assertIn("if: steps.report-artifact.outcome == 'failure'", self.source_check)

    def test_android_signing_helper_restores_private_file_without_overwriting(self):
        match = re.search(r"^          python3 - <<'PY'\n(.*?)^          PY\n", self.release, re.M | re.S)
        self.assertIsNotNone(match)
        code = textwrap.dedent(match.group(1))
        fixture = b'fixture-keystore-bytes'
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            keystore = directory / 'guoguo-release.jks'
            environment_file = directory / 'environment'

            def restore(payload):
                return subprocess.run([sys.executable, '-c', code], capture_output=True, text=True, env={
                    **os.environ,
                    'ANDROID_KEYSTORE_BASE64': payload,
                    'RUNNER_TEMP': temporary,
                    'GITHUB_ENV': str(environment_file),
                })

            invalid = restore('invalid base64!')
            self.assertNotEqual(invalid.returncode, 0)
            self.assertFalse(keystore.exists())
            payload = base64.b64encode(fixture).decode()
            restored = restore(payload)
            self.assertEqual(restored.returncode, 0, restored.stderr)
            self.assertEqual(keystore.read_bytes(), fixture)
            self.assertEqual(stat.S_IMODE(keystore.stat().st_mode), 0o600)
            self.assertEqual(environment_file.read_text(), f'GUOGUO_ANDROID_KEYSTORE={keystore}\n')
            keystore.write_bytes(b'keep-existing-file')
            self.assertNotEqual(restore(payload).returncode, 0)
            self.assertEqual(keystore.read_bytes(), b'keep-existing-file')


if __name__ == '__main__':
    unittest.main()
