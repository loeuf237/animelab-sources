# AnimeLab Official Sources & Extractors

Dépôt officiel des sources et extracteurs vidéo versionnés pour **AnimeLab** (SDK v1).

## URL du dépôt officiel

Dans **AnimeLab → Extensions → AnimeLab**, ce dépôt est préconfiguré par défaut :

- **Index minifié** : `https://raw.githubusercontent.com/loeuf237/animelab-sources/repo/index.min.json`
- **Signature de l’index** : `https://raw.githubusercontent.com/loeuf237/animelab-sources/repo/index.min.json.sig`
- **Clé publique Ed25519** : `public_key.pem`

## Structure du dépôt

```
sources/<id>/
  manifest.json
  source.py        # ou recipe.json pour les sources déclaratives
extractors/<id>/
  manifest.json
  extractor.py
scripts/build_repo.py
public_key.pem
```

## Mettre à jour une source ou un extracteur cassé

1. Modifier le fichier concerné (`sources/<id>/source.py` ou `extractors/<id>/extractor.py`).
2. Incrémenter le champ `"version"` (semver, ex. `1.0.0` → `1.0.1`) dans son `manifest.json`.
3. Pousser sur `main` : le workflow GitHub Actions [`publish-repo.yml`](.github/workflows/publish-repo.yml) valide, empacquète en `.zip`, calcule le SHA-256, signe chaque archive et `index.min.json` avec `ANIMELAB_REPO_SIGNING_KEY`, vérifie les signatures et publie la branche `repo`.
4. Dans AnimeLab, cliquer sur **Actualiser les dépôts** puis **Mettre à jour** — aucune mise à jour de l’application principale n’est nécessaire.
