# AnimeLab Official Sources & Extractors

Official repository of versioned anime sources and video host extractors for **AnimeLab** (SDK v1).

## Official Repository Endpoints

Preconfigured by default in **AnimeLab → Extensions → AnimeLab**:

- **Minified index**: `https://raw.githubusercontent.com/loeuf237/animelab-sources/repo/index.min.json`
- **Detached signature**: `https://raw.githubusercontent.com/loeuf237/animelab-sources/repo/index.min.json.sig`
- **Ed25519 public key**: `public_key.pem`

## Repository Layout

```text
sources/<id>/
  manifest.json
  source.py        # or recipe.json for declarative JSON sources
extractors/<id>/
  manifest.json
  extractor.py
scripts/build_repo.py
public_key.pem
```

## Updating a Broken Source or Extractor

1. Edit the source or extractor implementation (`sources/<id>/source.py` or `extractors/<id>/extractor.py`).
2. Bump the semver `"version"` field (e.g. `1.0.0` → `1.0.1`) in its `manifest.json`.
3. Validate locally before pushing:
   ```bash
   python scripts/build_repo.py validate --catalog .
   ```
4. Push to `main`. GitHub Actions ([`.github/workflows/publish-repo.yml`](.github/workflows/publish-repo.yml)) validates every manifest/AST, builds deterministic `.zip` archives, computes SHA-256 digests, signs packages and `index.min.json` with `ANIMELAB_REPO_SIGNING_KEY`, verifies all signatures against `public_key.pem`, and force-publishes the `repo` branch.
5. In AnimeLab, click **Check for updates** and update only the changed plugin — no core app update required.
