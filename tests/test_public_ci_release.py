import json
from pathlib import Path
import re
import shlex

from readme_contract import assert_source_maintenance_notice, assert_upstream_release_history, assert_grok_readme_features

ROOT = Path(__file__).resolve().parents[1]


def test_source_maintenance_disables_publication_and_deployment_jobs():
    for filename in ("pages.yml", "release-assets.yml", "release-candidate-smoke.yml"):
        workflow = (ROOT / ".github" / "workflows" / filename).read_text(encoding="utf-8")
        jobs = re.split(r"(?m)^  [a-z][a-z0-9-]*:\s*$", workflow.split("jobs:\n", 1)[1])[1:]
        assert jobs, filename
        for job in jobs:
            assert "    if: ${{ false }}" in job, filename
    pages = (ROOT / ".github" / "workflows" / "pages.yml").read_text(encoding="utf-8")
    assert "  push:" not in pages


def test_node_suites_discover_every_behavior_test_once():
    scripts = json.loads((ROOT / "package.json").read_text(encoding="utf-8"))["scripts"]
    suites = {}
    for command in ("test:frontend", "test:extension"):
        runner, flag, *patterns = shlex.split(scripts[command])
        assert [runner, flag] == ["node", "--test"]
        selected = [path for pattern in patterns for path in ROOT.glob(pattern)]
        assert selected and len(set(selected)) == len(selected)
        suites[command] = set(selected)
    assert not suites["test:frontend"].intersection(suites["test:extension"])
    assert set.union(*suites.values()) == set((ROOT / "tests").rglob("*.test.mjs"))


def test_ci_workflow_runs_full_public_alpha_checks():
    workflow_path = ROOT / ".github" / "workflows" / "ci.yml"
    assert workflow_path.exists()
    workflow = workflow_path.read_text(encoding="utf-8")

    assert "name: CI" in workflow
    assert "pull_request:" in workflow
    assert "push:" in workflow
    assert "branches: [main, codex/sub2api-images]" in workflow
    assert "actions/checkout@v5" in workflow
    assert "actions/setup-node@v5" in workflow
    assert "node-version: 24" in workflow
    assert "actions/setup-python@v6" in workflow
    assert "python-version: '3.11'" in workflow
    assert workflow.count("python -m pip install uv==0.12.16") == 3
    assert workflow.count("python -m uv sync --locked --extra dev --python 3.11") == 3
    assert workflow.count("python -m uv run --no-sync python -m pytest") == 5
    assert workflow.count("run: npm ci") == 2
    assert "run: npm install" not in workflow
    assert "python -m pytest -q" in workflow
    assert "npm run build" in workflow
    assert "npm run build:demo" in workflow
    assert workflow.index("run: npm run build\n") < workflow.index("run: python -m uv run --no-sync python -m pytest -q")


def test_ci_parallel_suites_keep_coverage_and_required_checks():
    workflow = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    sections = re.split(r"(?m)^  ([a-z][a-z-]+):$", workflow.split("jobs:\n", 1)[1])
    jobs = dict(zip(sections[1::2], sections[2::2]))
    assert "continue-on-error" not in workflow
    for gate, worker in (("test", "linux-checks"), ("windows-installer", "windows-checks")):
        assert "fail-fast: false" in jobs[worker]
        assert f"needs: {worker}" in jobs[gate]
        assert "if: ${{ always() }}" in jobs[gate]
        assert 'run: test "${{ needs.' + worker + '.result }}" = success' in jobs[gate]

    linux = jobs["linux-checks"]
    assert "suite: [agent, core]" in linux
    assert linux.count("if: matrix.suite == 'agent'") == 1
    agent, *core = linux.split("if: matrix.suite == 'agent'")[1].split("if: matrix.suite == 'core'")
    assert "pytest -q --durations=10 tests/test_agent_*.py" in agent
    assert "pytest -q --durations=10 --ignore-glob='tests/test_agent_*.py'" in core[0]
    assert "npm run test:frontend" in core[1]
    assert "npm run build:extension" in core[2] and "npm run test:extension" in core[2]
    assert "npm run build:demo" in core[3]

    windows = jobs["windows-checks"]
    assert "suite: [installer, data-network, smoke]" in windows
    data = windows.split("if: matrix.suite == 'data-network'")[1].split("if: matrix.suite == 'smoke'")[0]
    portable = re.findall(r"^          (tests/\S+)$", jobs["macos-backup-restore"], re.M)
    assert "tests/test_library_archives.py" in portable
    assert "tests/test_library_restore_publication.py" in portable
    assert "tests/test_native_recovery_archives.py" in portable
    assert sorted(re.findall(r"^          (tests/\S+)$", data, re.M)) == sorted(portable + [
        "tests/test_openai_codex_native.py::test_codex_native_rejects_real_result_root_junction_before_provider_call",
        "tests/test_api_direct_route.py", "tests/test_api_windows_inventory.py",
        "tests/test_api_network.py", "tests/test_api_network_integration.py",
    ])


def test_ci_covers_stacked_prs_without_cancelling_push_or_manual_runs():
    workflow = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    pr_event = workflow.split("  pull_request:", 1)[1].split("  workflow_dispatch:", 1)[0]
    assert "branches" not in pr_event
    assert "paths" not in pr_event
    assert "github.event_name }}-${{ github.event.pull_request.number || github.run_id" in workflow
    assert "cancel-in-progress: ${{ github.event_name == 'pull_request' }}" in workflow
    assert "pull_request_target:" not in workflow
    for name in ("test", "windows-installer", "macos-backup-restore"):
        assert re.search(rf"(?m)^  {name}:$", workflow)
    assert "if: ${{ false }}" not in workflow


def test_alpha_release_notes_are_public_safe_and_actionable():
    notes_path = ROOT / "docs" / "releases" / "v0.1.0-alpha.md"
    assert notes_path.exists()
    notes = notes_path.read_text(encoding="utf-8")

    assert "# Image Prompt Library v0.1.0-alpha" in notes
    assert "https://eddietyp.github.io/image-prompt-library/" in notes
    assert "read-only online sandbox" in notes
    assert "compressed" in notes
    assert "local-first" in notes
    assert "SQLite" in notes
    assert "wuyoscar/gpt_image_2_skill" in notes
    assert "CC BY 4.0" in notes
    assert "AGPL-3.0-or-later" in notes
    assert "Commercial licenses" in notes
    assert "Known limitations" in notes
    assert "Python 3.10+" in notes
    assert "./scripts/setup.sh" in notes
    assert "./scripts/start.sh" in notes
    assert "./scripts/install-sample-data.sh en" in notes

    assert "/Users/" not in notes
    assert ".local-work" not in notes
    assert "OpenNana" not in notes
    assert "token" not in notes.lower()
    assert "secret" not in notes.lower()


def test_v02_release_notes_describe_mobile_preview_and_versioned_pages():
    notes_path = ROOT / "docs" / "releases" / "v0.2.0-alpha.md"
    assert notes_path.exists()
    notes = notes_path.read_text(encoding="utf-8")

    assert "# Image Prompt Library v0.2.0-alpha" in notes
    assert "current 0.2 preview" in notes
    assert "https://eddietyp.github.io/image-prompt-library/v0.2/" in notes
    assert "https://eddietyp.github.io/image-prompt-library/v0.1/" in notes
    assert "two-column masonry" in notes
    assert "selected-collection dock" in notes
    assert "Versioned GitHub Pages" in notes
    assert "`/` is a lightweight version chooser" in notes
    assert "read-only online sandboxes" in notes
    assert "AGPL-3.0-or-later" in notes
    assert "wuyoscar/gpt_image_2_skill" in notes
    assert "freestylefly/awesome-gpt-image-2" in notes
    assert "Python 3.10+" in notes

    assert "/Users/" not in notes
    assert ".local-work" not in notes
    assert "OpenNana" not in notes
    assert "token" not in notes.lower()
    assert "secret" not in notes.lower()


def test_v03_release_notes_describe_multilingual_provenance_vault():
    notes_path = ROOT / "docs" / "releases" / "v0.3.0-alpha.md"
    assert notes_path.exists()
    notes = notes_path.read_text(encoding="utf-8")

    assert "# Image Prompt Library v0.3.0-alpha" in notes
    assert "Multilingual provenance-aware prompt vault" in notes
    assert "https://eddietyp.github.io/image-prompt-library/v0.3/" in notes
    assert "https://eddietyp.github.io/image-prompt-library/v0.2/" in notes
    assert "510 references" in notes
    assert "English / Traditional Chinese / Simplified Chinese" in notes
    assert "schema v2" in notes
    assert "source/original prompt" in notes
    assert "machine translations" in notes
    assert "OpenCC script conversions" in notes
    assert "wuyoscar/gpt_image_2_skill" in notes
    assert "freestylefly/awesome-gpt-image-2" in notes
    assert "read-only" in notes
    assert "local installation" in notes
    assert "AGPL-3.0-or-later" in notes

    assert "/Users/" not in notes
    assert ".local-work" not in notes
    assert "OpenNana" not in notes
    assert "token" not in notes.lower()
    assert "secret" not in notes.lower()

def test_release_assets_workflow_packages_only_current_version_assets():
    workflow_path = ROOT / ".github" / "workflows" / "release-assets.yml"
    assert workflow_path.exists()
    workflow = workflow_path.read_text(encoding="utf-8")

    assert "rm -rf dist-release" in workflow
    assert 'scripts/package-release.sh "$VERSION" --skip-build' in workflow
    assert "dist-release/image-prompt-library-${{ env.VERSION }}.tar.gz" in workflow
    assert "dist-release/image-prompt-library-${{ env.VERSION }}.tar.gz.sha256" in workflow
    assert "dist-release/image-prompt-library-${{ env.VERSION }}.manifest.json" in workflow
    assert 'test "$GITHUB_SHA" = "$HEAD_SHA"' in workflow
    assert 'gh api --paginate --slurp "repos/$GITHUB_REPOSITORY/releases?per_page=100"' in workflow
    assert 'releases/$RELEASE_ID' in workflow
    assert "Existing release contains unknown or duplicate assets" in workflow
    assert "RESUME_PUBLISHED" in workflow
    assert "if: env.RESUME_PUBLISHED != 'true'" in workflow
    assert "for attempt in 1 2 3 4 5" in workflow
    assert "target_commitish:" not in workflow
    assert "npm run test:frontend" in workflow
    assert "push:" not in workflow
    assert "refs/heads/main" in workflow
    assert "ref: ${{ github.sha }}" in workflow
    assert "token: ${{ github.token }}" in workflow
    assert "persist-credentials: false" in workflow
    assert "group: release-publication" in workflow
    assert "Refs created by GITHUB_TOKEN do not recursively trigger this workflow" in workflow
    assert 'if [ "$GITHUB_REF" != "refs/heads/main" ]' in workflow
    assert "Release candidates must be dispatched from main" in workflow
    assert "IS_PRERELEASE=true" in workflow
    assert "REQUESTED_PRERELEASE" not in workflow
    assert "Create exact release tag after local verification" in workflow
    assert 'if: env.CREATE_TAG == \'true\'' in workflow
    assert 'gh api --method POST "repos/$GITHUB_REPOSITORY/git/refs"' in workflow
    assert '-f ref="refs/tags/$VERSION" -f sha="$SOURCE_SHA"' in workflow
    assert "GitHub did not create the release tag at the verified source commit" in workflow
    assert "An existing GitHub release has no matching tag" in workflow
    assert workflow.index("Package and verify release assets") < workflow.index("Create exact release tag after local verification")
    assert workflow.index("Create exact release tag after local verification") < workflow.index("Upload assets to a draft release")
    assert "Revalidate remote tag before release upload" in workflow
    assert workflow.count('git ls-remote origin "refs/tags/$VERSION^{}"') == 2
    assert "for attempt in 1 2 3 4 5" in workflow
    assert '"$IS_PRERELEASE" "$RUNNER_TEMP/assets.tsv"' in workflow
    assert 'expected_prerelease = prerelease_value.lower() == "true"' in workflow
    assert 'expected_prerelease = "-" in version' not in workflow
    assert workflow.count('--source-sha "$SOURCE_SHA"') == 4
    assert workflow.count("--capability portable-backup-v1") == 2

    contributing = (ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8")
    assert "retained design, currently disabled" in contributing
    assert "not an available update path today" in contributing
    assert "Manual release workflow dispatches are candidate-only" in contributing
    assert "Release candidate install update rollback smoke" in contributing
    assert "Leave the release marked as a prerelease if any platform fails" in contributing
    assert "prerelease=false" in contributing
    assert "make_latest=true" in contributing
    assert "do not retag or re-upload" in contributing


def test_release_candidate_smoke_uses_public_assets_and_default_user_paths():
    workflow_path = ROOT / ".github" / "workflows" / "release-candidate-smoke.yml"
    assert workflow_path.exists()
    workflow = workflow_path.read_text(encoding="utf-8")

    assert "workflow_dispatch:" in workflow
    assert "contents: read" in workflow
    assert "group: release-publication" in workflow
    assert "ubuntu-latest" in workflow
    assert "macos-latest" in workflow
    assert "windows-latest" in workflow
    assert "fail-fast: false" in workflow
    assert 'default: \'v0.9.0\'' in workflow
    assert "for example, v0.10.0" in workflow
    assert "Candidate is not the requested published prerelease" in workflow
    assert "Candidate assets are not the exact expected set" in workflow
    assert "The rollback baseline must be a stable bare SemVer tag" in workflow
    assert 'gh api "repos/$GITHUB_REPOSITORY/releases/latest"' in workflow
    assert "Latest release no longer points to the stable rollback baseline" in workflow
    assert "gh release download" in workflow
    assert "persist-credentials: false" in workflow
    assert "unset GH_TOKEN" in workflow
    assert '--source-sha "$TAG_SHA" --capability portable-backup-v1' in workflow
    assert 'test ! -e "$HOME/.image-prompt-library"' in workflow
    assert 'test ! -e "$HOME/ImagePromptLibrary"' in workflow
    assert 'bash "$installer" --version "$BASELINE_VERSION"' in workflow
    assert "PYTHON: python" not in workflow
    assert '"$app" update --version "$CANDIDATE_VERSION"' in workflow
    assert 'if "$app" rollback; then' in workflow
    assert 'bash "$candidate_installer" --version "$CANDIDATE_VERSION"' in workflow
    assert workflow.count('"$app" uninstall') == 2
    assert 'Join-Path $env:LOCALAPPDATA "ImagePromptLibrary"' in workflow
    assert 'Join-Path $env:USERPROFILE "ImagePromptLibrary"' in workflow
    assert "-NoStart -NoBrowser" in workflow
    assert 'Invoke-App -Arguments @("update", "--version", $env:CANDIDATE_VERSION)' in workflow
    assert 'Invoke-App -Arguments @("rollback")' in workflow
    assert '-File $candidateInstaller -Version $env:CANDIDATE_VERSION -NoStart -NoBrowser' in workflow
    assert workflow.count('Invoke-App -Arguments @("uninstall")') == 2
    assert "release-smoke-sentinel.txt" in workflow
    assert '"$app" backup --output "$backup"' in workflow
    assert '"$app" restore "$backup" --yes' in workflow
    assert 'Invoke-App -Arguments @("backup", "--output", $backup)' in workflow
    assert 'Invoke-App -Arguments @("restore", $backup, "--yes")' in workflow
    assert "app_root = Path(sys.argv[1]).resolve()" in workflow
    assert "sys.path.insert(0, str(app_root))" in workflow
    assert "library = Path(sys.argv[2])" in workflow
    assert "& $candidatePython $fixtureScript $candidateRoot $library" in workflow
    assert "& $candidatePython $fixtureScript $library" not in workflow
    app_root_index = workflow.index("app_root = Path(sys.argv[1]).resolve()")
    path_insert_index = workflow.index("sys.path.insert(0, str(app_root))", app_root_index)
    backend_import_index = workflow.index("from backend.db import init_db", app_root_index)
    assert app_root_index < path_insert_index < backend_import_index
    assert workflow.count('target = "library/originals/release-smoke-sentinel.txt"') == 2
    assert workflow.count('payload = bytes([payload[0] ^ 0x01]) + payload[1:]') == 2
    assert "payload[-1] ^= 0x01" not in workflow
    assert "$bytes[$bytes.Length - 1]" not in workflow
    assert "IMAGE_PROMPT_LIBRARY_PREFIX" not in workflow
    assert "IMAGE_PROMPT_LIBRARY_PATH" not in workflow
    assert "The promotable candidate must use a bare SemVer tag" in workflow
    assert "contents: write" not in workflow
    assert "prerelease=false" not in workflow


def test_v010_release_docs_define_stable_update_behavior():
    notes_path = ROOT / "docs" / "releases" / "v0.10.0.md"
    assert notes_path.exists()
    notes = notes_path.read_text(encoding="utf-8")
    current_notes = (ROOT / "docs" / "releases" / "v0.11.2.md").read_text(encoding="utf-8")
    installation = (ROOT / "docs" / "INSTALLATION.md").read_text(encoding="utf-8")
    readme_names = ("README.md", "README_zh-TW.md", "README_zh-CN.md")
    readmes = [(ROOT / name).read_text(encoding="utf-8") for name in readme_names]
    posix_installer = (ROOT / "scripts" / "install.sh").read_text(encoding="utf-8")
    windows_installer = (ROOT / "scripts" / "install.ps1").read_text(encoding="utf-8")

    assert "# Image Prompt Library v0.10.0" in notes
    assert "`v0.10.0` introduced the features below" in notes
    assert "`v0.11.2` is the current stable release" in current_notes
    assert "Explore" in notes
    assert "appearance choices" in notes
    assert "Generation review" in notes
    assert "Normal install and update commands select it by default" in current_notes
    assert "newest compatible stable release" in installation
    assert "currently `v0.11.2`" in installation
    assert "To test `v0.10.0` while it is a prerelease" not in installation
    assert "only when intentionally testing that prerelease" not in installation
    assert "prerelease candidate" not in notes.lower()
    assert "stable promotion" not in notes.lower()
    assert "## Release gate" not in notes
    assert "No paid generation request" not in notes
    for filename, readme in zip(readme_names, readmes):
        assert "**v0.11.2**" in readme
        assert_source_maintenance_notice(readme, filename)
        assert_upstream_release_history(readme, filename)
    assert "`v0.10.0` is the current stable release" not in readmes[0]
    assert "`v0.10.0` 已是目前 stable release" not in readmes[1]
    assert "`v0.10.0` 已是当前 stable release" not in readmes[2]
    assert "`v0.10.2` is the current stable release" not in readmes[0]
    assert "`v0.10.2` 已是目前 stable release" not in readmes[1]
    assert "`v0.10.2` 已是当前 stable release" not in readmes[2]
    for readme in readmes:
        # Model candidates are valid content; only release-candidate claims are stale.
        assert "prerelease candidate" not in readme.lower()
        assert "release candidate" not in readme.lower()
        assert "release gate" not in readme.lower()
    assert 'release.get("prerelease")' in posix_installer
    assert "$candidate.prerelease" in windows_installer


def test_v011_docs_preserve_grok_release_history():
    notes = (ROOT / "docs" / "releases" / "v0.11.0.md").read_text(encoding="utf-8")
    assert "# Image Prompt Library v0.11.0" in notes
    assert "`v0.11.0` introduced the features below" in notes
    assert "`v0.11.0` is the current stable release" not in notes
    assert "This release adds" in notes
    assert "## Generate with Grok" in notes
    assert notes.index("## Generate with Grok") < notes.index("## Choose a default provider")
    for label in (
        "Config → Providers", "Grok OAuth", "Default AI provider",
        "Suggest title", "Use title", "via ChatGPT", "via Grok",
        "grok-imagine-image-2.0", "Low or Medium", "1K or 2K",
    ):
        assert label in notes
    assert "browser authorization" in notes
    assert "do not need to enter an API key" in notes
    assert "three reference images" in notes
    assert "experimental" in notes
    assert "quotas" in notes
    assert "charges" in notes
    assert "Only prompt text" in notes
    assert "does not silently switch" in notes
    assert "provider and model details" in notes
    assert "same card" in notes
    assert "Batch **Tag**" in notes
    assert "Batch **Move**" in notes
    assert "Back up your library" in notes
    assert "demo remains read-only" in notes
    for document in ("INSTALLATION.md", "BACKUP_AND_RESTORE.md", "GENERATION.md"):
        assert f"https://github.com/EddieTYP/image-prompt-library/blob/main/docs/{document}" in notes
    for internal_term in ("exact-head", "smoke matrix", "release gate", ".qa-", "PR #"):
        assert internal_term not in notes

    for filename in ("README.md", "README_zh-TW.md", "README_zh-CN.md"):
        readme = (ROOT / filename).read_text(encoding="utf-8")
        assert_grok_readme_features(readme, filename)
        assert_upstream_release_history(readme, filename)
        assert "docs/assets/screenshots/generation-grok-provider.png" in readme


def test_v0112_release_notes_explain_direct_images_and_limitations():
    notes = (ROOT / "docs" / "releases" / "v0.11.2.md").read_text(encoding="utf-8")
    for text in (
        "direct Images generation and editing endpoints",
        "terra / sol / luna chat-model selector",
        "Grok generation and title suggestions are unchanged",
        "historical job settings remain available",
        "no automatic fallback",
        "requests, not guarantees",
        "decoded image dimensions",
        "not** add verified GPT Image 2.5 support",
        "image-prompt-library update",
    ):
        assert text in notes
    for filename in ("README.md", "README_zh-TW.md", "README_zh-CN.md"):
        readme = (ROOT / filename).read_text(encoding="utf-8")
        assert_upstream_release_history(readme, filename)
        for stale_label in ("Next-release change", "下一版改動", "下一版改动"):
            assert stale_label not in readme
    assert "next release" not in (ROOT / "docs" / "GENERATION.md").read_text(encoding="utf-8").lower()
    source_notes = (ROOT / "docs" / "releases" / "unreleased.md").read_text(encoding="utf-8")
    assert "independent source edition" in source_notes
    assert "no standalone Release" in source_notes
    assert "not a new" in source_notes and "upstream project" in source_notes
    assert "No unreleased changes" not in source_notes


def test_v0101_release_notes_explain_the_update_fix_to_users():
    notes_path = ROOT / "docs" / "releases" / "v0.10.1.md"
    assert notes_path.exists()
    notes = notes_path.read_text(encoding="utf-8")

    assert "# Image Prompt Library v0.10.1" in notes
    assert "latest stable release" in notes
    assert "public request limit" in notes
    assert "Opening Settings reuses the recent result" in notes
    assert "Check for updates" in notes
    assert "older compatible stable release" in notes
    assert "release gate" not in notes.lower()
    assert "paid generation" not in notes.lower()


def test_v0102_release_notes_explain_the_generation_model_refresh_to_users():
    notes_path = ROOT / "docs" / "releases" / "v0.10.2.md"
    assert notes_path.exists()
    notes = notes_path.read_text(encoding="utf-8")

    assert "# Image Prompt Library v0.10.2" in notes
    assert "`v0.10.2` is a previous release" in notes
    assert "latest stable release" in notes
    assert "`gpt-5.6-terra` is the recommended default" in notes
    assert "`gpt-5.6-sol`" in notes
    assert "`gpt-5.6-luna`" in notes
    assert "`gpt-image-2` remains the image model" in notes
    assert "release gate" not in notes.lower()
    assert "paid generation" not in notes.lower()


def test_v082_release_docs_and_smoke_cover_exact_v080_posix_migration():
    workflow = (ROOT / ".github" / "workflows" / "release-candidate-smoke.yml").read_text(encoding="utf-8")
    installation = (ROOT / "docs" / "INSTALLATION.md").read_text(encoding="utf-8")
    notes_path = ROOT / "docs" / "releases" / "v0.8.2.md"
    assert notes_path.exists()
    notes = notes_path.read_text(encoding="utf-8")

    for document in (installation, notes):
        assert "exactly `v0.8.0`" in document
        assert "scripts/load-env.sh" in document
        assert "scripts/install-sample-data.sh" in document
        assert "appctl.sh" in document
        assert "backend" in document.lower()
        assert "frontend" in document.lower()
        assert "private library" in document.lower()
        assert "auth/config" in document.lower()
    assert "does not retag or replace v0.8.1" in notes
    assert "source controller version" in notes
    assert "SHA256" in notes
    assert "backup.sh" in notes
    assert 'if [ "$BASELINE_VERSION" = "v0.8.0" ]; then' in workflow
    assert 'cat "$HOME/.image-prompt-library/app/previous/VERSION"' in workflow
    assert 'cmp "$HOME/.image-prompt-library/app/current/$script" "$HOME/.image-prompt-library/app/previous/$script"' in workflow
    assert ".rollback-migration.json" in workflow
    assert "source_controller_version" in workflow
    assert 'marker.get("state") != "complete"' in workflow


def test_v081_release_notes_describe_safety_and_legacy_posix_boundary():
    notes_path = ROOT / "docs" / "releases" / "v0.8.1.md"
    assert notes_path.exists()
    notes = notes_path.read_text(encoding="utf-8")

    assert "GenerationJob.metadata.error_kind" in notes
    assert "Config → Providers" in notes
    assert "OAuth and provider configuration paths" in notes
    assert "atomic pointer replacement" in notes
    assert "exact source commit" in notes
    assert "posix-shell-v1" in notes
    assert "fails closed" in notes
    assert "legacy shell-evaluated `.env`" in notes
    assert "windows-latest" in notes
    assert "macos-latest" in notes
    assert "ubuntu-latest" in notes
    assert "paid image-generation request" in notes


def test_v04_release_notes_describe_chatgpt_oauth_generation_and_installer():
    notes_path = ROOT / "docs" / "releases" / "v0.4.0-alpha.md"
    assert notes_path.exists()
    notes = notes_path.read_text(encoding="utf-8")

    assert "# Image Prompt Library v0.4.0-alpha" in notes
    assert "ChatGPT OAuth" in notes
    assert "direct image generation" in notes
    assert "Online Read Only Demo" in notes
    assert "https://eddietyp.github.io/image-prompt-library/v0.4/" in notes
    assert "https://eddietyp.github.io/image-prompt-library/v0.3/" in notes
    assert "openai_codex_oauth_native" in notes
    assert "GenerationJob result inbox" in notes
    assert "Save as new item" in notes
    assert "versioned release installer" in notes
    assert "--version" in notes
    assert "image-prompt-library update --version v0.4.0-alpha" in notes
    assert "image-prompt-library rollback" in notes
    assert "131" in notes
    assert "AGPL-3.0-or-later" in notes

    assert "/Users/" not in notes
    assert ".local-work" not in notes
    assert "OpenNana" not in notes
    assert "token" not in notes.lower()
    assert "secret" not in notes.lower()

def test_v05_release_notes_describe_local_generation_studio_beta():
    notes_path = ROOT / "docs" / "releases" / "v0.5.0-beta.md"
    assert notes_path.exists()
    notes = notes_path.read_text(encoding="utf-8")

    assert "# Image Prompt Library v0.5.0-beta" in notes
    assert "Local Generation Studio" in notes
    assert "Online Read Only Demo" in notes
    assert "https://eddietyp.github.io/image-prompt-library/v0.4/" in notes
    assert "openai_codex_oauth_native" in notes
    assert "aspect ratio" in notes
    assert "Auto`, `Standard`, and `High`" in notes
    assert "two concurrent jobs" in notes
    assert "Cancel" in notes
    assert "cancelled" in notes
    assert "soft cancellation" in notes
    assert "image-prompt-library update --version v0.5.0-beta" in notes
    assert "image-prompt-library rollback" in notes
    assert "137" in notes
    assert "AGPL-3.0-or-later" in notes

    assert "/Users/" not in notes
    assert ".local-work" not in notes
    assert "OpenNana" not in notes
    assert "token" not in notes.lower()
    assert "secret" not in notes.lower()

def test_v06_release_notes_describe_generation_workflow_and_attachment_edits_beta():
    notes_path = ROOT / "docs" / "releases" / "v0.6.0-beta.md"
    assert notes_path.exists()
    notes = notes_path.read_text(encoding="utf-8")

    assert "# Image Prompt Library v0.6.0-beta" in notes
    assert "Generation Workflow & Attachment Edits" in notes
    assert "Online Read Only Demo" in notes
    assert "https://eddietyp.github.io/image-prompt-library/v0.6/" in notes
    assert "first-run UI language" in notes
    assert "attachment" in notes
    assert "image edit" in notes
    assert "aspect ratio `Auto`" in notes
    assert "Save-as-new author" in notes
    assert "Account Management" in notes
    assert "image-prompt-library update --version v0.6.0-beta" in notes
    assert "image-prompt-library rollback" in notes
    assert "166" in notes
    assert "AGPL-3.0-or-later" in notes

    assert "/Users/" not in notes
    assert ".local-work" not in notes
    assert "OpenNana" not in notes
    assert "token" not in notes.lower()
    assert "secret" not in notes.lower()


def test_v061_release_notes_describe_save_as_new_metadata_and_image_actions_beta():
    notes_path = ROOT / "docs" / "releases" / "v0.6.1-beta.md"
    assert notes_path.exists()
    notes = notes_path.read_text(encoding="utf-8")

    assert "# Image Prompt Library v0.6.1-beta" in notes
    assert "Save-as-new Metadata & Image Actions" in notes
    assert "Online Read Only Demo" in notes
    assert "https://eddietyp.github.io/image-prompt-library/v0.6/" in notes
    assert "comma-separated" in notes
    assert "Collection suggestions" in notes
    assert "Source Language" in notes
    assert "ENG`, `繁中`, and `簡中`" in notes
    assert "notes for new generated items to empty" in notes
    assert "original image" in notes
    assert "Download actions" in notes
    assert "image-prompt-library update --version v0.6.1-beta" in notes
    assert "image-prompt-library rollback" in notes
    assert "168" in notes
    assert "AGPL-3.0-or-later" in notes

    assert "/Users/" not in notes
    assert ".local-work" not in notes
    assert "OpenNana" not in notes
    assert "token" not in notes.lower()
    assert "secret" not in notes.lower()

def test_v071_release_notes_describe_queue_recovery_and_search_sort_beta():
    notes_path = ROOT / "docs" / "releases" / "v0.7.1-beta.md"
    assert notes_path.exists()
    notes = notes_path.read_text(encoding="utf-8")

    assert "# Image Prompt Library v0.7.1-beta" in notes
    assert "Queue Recovery" in notes
    assert "sort:updated" in notes
    assert "sort:created" in notes
    assert "sort:title" in notes
    assert "Cancel" in notes
    assert "interrupted by backend restart" in notes
    assert "No database schema change" in notes
    assert "image-prompt-library update --version v0.7.1-beta" in notes
    assert "image-prompt-library rollback" in notes

    assert "/Users/" not in notes
    assert ".local-work" not in notes
    assert "OpenNana" not in notes
    assert "token" not in notes.lower()
    assert "secret" not in notes.lower()


def test_v074_release_notes_describe_reference_aware_queue_review_beta():
    notes_path = ROOT / "docs" / "releases" / "v0.7.4-beta.md"
    assert notes_path.exists()
    notes = notes_path.read_text(encoding="utf-8")

    assert "# Image Prompt Library v0.7.4-beta" in notes
    assert "Reference-Aware Queue Review" in notes
    assert "Used as ref" in notes
    assert "source_result_path" in notes
    assert "standalone generation panel" in notes
    assert "more than the most recent 50 jobs" in notes
    assert "Quick discard" in notes
    assert "No database schema change" in notes
    assert "image-prompt-library update --version v0.7.4-beta" in notes
    assert "image-prompt-library rollback" in notes

    assert "/Users/" not in notes
    assert ".local-work" not in notes
    assert "OpenNana" not in notes
    assert "token" not in notes.lower()
    assert "secret" not in notes.lower()


def test_v073_release_notes_describe_safer_queue_recovery_beta():
    notes_path = ROOT / "docs" / "releases" / "v0.7.3-beta.md"
    assert notes_path.exists()
    notes = notes_path.read_text(encoding="utf-8")

    assert "# Image Prompt Library v0.7.3-beta" in notes
    assert "Safer Queue Recovery" in notes
    assert "Failed generation jobs can only be retried once" in notes
    assert "Already-retried failed jobs" in notes
    assert "Stale running jobs" in notes
    assert "retried_by_generation_job_id" in notes
    assert "retry_of_generation_job_id" in notes
    assert "failed_retry" in notes
    assert "stale_running_marked_failed" in notes
    assert "exclude developer/maintenance tooling" in notes
    assert "No database schema change" in notes
    assert "image-prompt-library update --version v0.7.3-beta" in notes
    assert "image-prompt-library rollback" in notes

    assert "/Users/" not in notes
    assert ".local-work" not in notes
    assert "OpenNana" not in notes
    assert "token" not in notes.lower()
    assert "secret" not in notes.lower()


def test_v062_release_notes_describe_update_reliability_fixes_beta():
    notes_path = ROOT / "docs" / "releases" / "v0.6.2-beta.md"
    assert notes_path.exists()
    notes = notes_path.read_text(encoding="utf-8")

    assert "# Image Prompt Library v0.6.2-beta" in notes
    assert "Update Reliability Fixes" in notes
    assert "Online Read Only Demo" in notes
    assert "https://eddietyp.github.io/image-prompt-library/v0.6/" in notes
    assert "browser-triggered app updates" in notes
    assert "macOS launchd" in notes
    assert "runtime Python" in notes
    assert "CLI `image-prompt-library update`" in notes
    assert "non-default service label" in notes
    assert "No database schema change" in notes
    assert "image-prompt-library update --version v0.6.2-beta" in notes
    assert "image-prompt-library rollback" in notes
    assert "171" in notes
    assert "AGPL-3.0-or-later" in notes

    assert "/Users/" not in notes
    assert ".local-work" not in notes
    assert "OpenNana" not in notes
    assert "token" not in notes.lower()
    assert "secret" not in notes.lower()
