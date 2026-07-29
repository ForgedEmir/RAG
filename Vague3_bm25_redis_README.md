# Vague 3 - BM25 partagé via Redis + QDRANT_URL obligatoire en multi-tenant

4 fixes implémentés suite au récap des 6 bugs de scaling multi-worker/replica. Cette vague traite les bugs 1, 3A, 3B (le bonus) et la cleanup de TO_FIX.md.

## Contexte

Après les Vagues 1 (critical fixes) et 2 (tenant isolation), un récap identifiait 6 bugs liés au scaling multi-worker/replica :
- Bug 1 : BM25 incohérent entre workers
- Bug 2 : check_patterns() non utilisée (normal, retiré de la liste)
- Bug 3A : Fallback silencieux vers Qdrant local en prod
- Bug 3B : Corpus BM25 non partagé entre replicas
- Bug 3C : Lock fichier _is_first_worker() (déprioritisé, couvert par 1+3B)
- Bug 4 : JWT vérifié via appel réseau Supabase (déprioritisé, Vague 4)

Bugs 1 et 3B sont le même problème (le corpus BM25 n'est pas partagé entre workers/replicas). Cette vague les règle ensemble via Redis.

## Fichiers modifiés (7) + 1 fichier supprimé

### Code source (6)
- `main.py` - log du mode multi-tenant au démarrage
- `src/ingestion/vector_store.py` - guard MULTI_TENANT=true requiert QDRANT_URL
- `src/ingestion/run.py` - `_publish_bm25_to_redis(corpus)` + invalidation dans `bootstrap_bm25_from_qdrant`
- `src/search/search.py` - BM25 shared via Redis (lecture + version check throttled)
- `.env.example` - documentation MULTI_TENANT + BM25_REDIS_CHECK_INTERVAL
- `.gitignore` - ajout de TO_FIX.md

### Tests (1)
- `src/tests/conftest.py` - reset `_bm25_versions` entre tests

### Fichier supprimé (1)
- `TO_FIX.md` - commité par accident dans "Fix V2 isolation", supprimé de l'historique futur

## Application

### Option A - Appliquer les 5 commits (préserve l'historique)

```bash
cd ~/Documents/HELMo/Programmation\ Gestion\ des\ Données/Oracle-LoreKeeper
git checkout Ediz
git checkout -b feature/vague3-bm25-redis
git am /path/to/patches/*.patch
git log --oneline -6
```

### Option B - Copier les fichiers à la main (flat commit)

```bash
cd ~/Documents/HELMo/Programmation\ Gestion\ des\ Données/Oracle-LoreKeeper
git checkout Ediz
git checkout -b feature/vague3-bm25-redis

# IMPORTANT : supprimer TO_FIX.md (il a été committé par accident dans V2)
git rm TO_FIX.md

# Copier les 7 fichiers depuis ce ZIP par-dessus ta working copy
# (main.py, src/ingestion/run.py, src/ingestion/vector_store.py, src/search/search.py,
#  src/tests/conftest.py, .env.example, .gitignore)

git add -A
git commit -m "feat: Vague 3 - BM25 shared via Redis + MULTI_TENANT guard (Bug 1+3A+3B)"
```

### Option C - Squash sur Ediz directement

```bash
git checkout Ediz
git rm TO_FIX.md
# Copier les 7 fichiers
git add -A
git commit -m "feat: Vague 3 - BM25 shared via Redis (Bug 1+3B) + QDRANT_URL guard (3A)"
git push origin Ediz
```

## Vérification après application

```bash
# 1. Lancer les tests
python -m pytest src/tests -q

# Résultat attendu :
# 194 passed, 9 failed (pré-existants), 4 skipped, 1 error
# Les 9 failures sont les mêmes qu'avant (FR->EN message mismatch +
# fichier/filename mismatch + scandir behavior + QUERY_EXPANSION default).
# Aucune régression introduite par cette vague.
```

Pour valider spécifiquement les fichiers modifiés :

```bash
python -m pytest src/tests/test_tenant_isolation.py \
                 src/tests/test_search.py \
                 src/tests/test_semantic_cache.py \
                 src/tests/test_run.py \
                 src/tests/test_watchdog.py -v
# Résultat attendu : 51 passed, 3 failed (pré-existants)
```

Pour vérifier que le guard MULTI_TENANT marche :

```bash
# Doit planter au démarrage
MULTI_TENANT=true python -c "from src.ingestion.vector_store import _get_client"
# Doit afficher : RuntimeError: QDRANT_URL is required when MULTI_TENANT=true...

# Doit marcher (fallback local Qdrant)
MULTI_TENANT=false python -c "from src.ingestion.vector_store import _get_client; print('OK')"
```

## Détail des 5 commits

### Commit 1 - chore: remove TO_FIX.md + gitignore
Le fichier `TO_FIX.md` (notes de travail locales) avait été committé par accident dans "Fix V2 isolation" (commit 29722f8). Supprimé du repo et ajouté à `.gitignore` pour éviter les accidents futurs.

### Commit 2 - fix: bootstrap_bm25_from_qdrant appelle invalidate_bm25_cache (bonus)
Bug bonus trouvé pendant la review de la Vague 3 : `bootstrap_bm25_from_qdrant()` écrivait le corpus rebuild sur disque mais n'appelait PAS `invalidate_bm25_cache()`, contrairement à `_save_bm25_corpus()` qui le fait. Les workers qui avaient déjà chargé un vieux corpus en mémoire ne le refreshaient jamais après le bootstrap.

### Commit 3 - fix: MULTI_TENANT=true requiert QDRANT_URL (Bug 3A)
En mode multi-tenant, le Qdrant local (path-based) ne supporte pas plusieurs workers ni replicas - chaque worker aurait son propre file-locked instance et corromprait les données silencieusement.

Fix :
- `vector_store.py` : raises RuntimeError à l'import si `MULTI_TENANT=true` et `QDRANT_URL` vide
- `main.py` : log clair du mode actif au démarrage

Choix de design : utiliser `MULTI_TENANT` env var (déjà introduite par T12 dans start.sh) plutôt que `APP_ENV=production`. La contrainte est sur le multi-worker/multi-replica, pas sur "production" en général. Un déploiement single-tenant prod peut encore utiliser le Qdrant local s'il ne lance qu'un seul worker.

### Commit 4 - feat: BM25 partagé via Redis (Bug 1+3B)
Le corpus BM25 était chargé depuis un fichier local (`bm25_corpus.json`) en mémoire par worker. En multi-worker / multi-replica, chaque worker avait sa propre vue (potentiellement stale) du corpus. Un fichier uploadé via `/api/upload` sur le worker A n'était pas visible par BM25 sur le worker B jusqu'à ce qu'ils rechargent tous les deux depuis le même disque (même container) - et jamais visible entre containers.

Fix - Redis devient la source de vérité partagée :

**Côté écriture (run.py)** :
- Nouvelle fonction `_publish_bm25_to_redis(corpus)` groupe les chunks par tenant_id et écrit :
  - `bm25:corpus:{tenant_id}` = JSON array des chunks du tenant (TTL 7 jours)
  - `bm25:version:{tenant_id}` = int monotonic INCR (TTL 7 jours)
- Write order : SET corpus BEFORE INCR version (pas de torn reads)
- Appelée depuis `_save_bm25_corpus()` ET `bootstrap_bm25_from_qdrant()`
- Fail-open : si Redis down, le fichier local reste le fallback

**Côté lecture (search.py)** :
- `_bm25_versions` : dict[tenant_id -> (version, last_check_ts)]
- `_get_bm25_for_tenant(tenant_id)` :
  - Redis version check throttlé à 30s par tenant (configurable via `BM25_REDIS_CHECK_INTERVAL`)
  - Si Redis version == version locale : retourne BM25Okapi cached (fast path)
  - Si Redis version différente OR cache miss : fetch corpus Redis, rebuild BM25Okapi, cache
  - Si Redis indispo : fallback sur fichier local (comportement actuel)
- `invalidate_bm25_cache()` clear aussi `_bm25_versions` pour que le worker local pick up ses propres writes immédiatement (sans attendre 30s)

**Choix de design** :
- Client Redis sync (réutilise `run.py._get_redis()` singleton, calls ~1ms)
- Pas de pub/sub, pas de polling thread - juste un check version à la demande throttlé à 30s. Plus simple, moins de moving parts, suffisant pour l'échelle B2B.
- TTL par tenant (7 jours) pour éviter la croissance non-bornée des tenants abandonnés.
- `BM25_REDIS_CHECK_INTERVAL` env var (défaut 30s) pour tuner le trade-off staleness/Redis calls.

### Commit 5 - docs: .env.example documente MULTI_TENANT et BM25_REDIS_CHECK_INTERVAL
Nouvelle section "Multi-tenant mode (production B2B)" dans `.env.example` qui documente :
- `MULTI_TENANT=false` (défaut) : mode single-tenant / dev
- `MULTI_TENANT=true` : QDRANT_URL obligatoire, MCP requiert MCP_TENANT_ID, BM25 partagé via Redis
- `BM25_REDIS_CHECK_INTERVAL=30` : fréquence de check Redis pour la version BM25

## Bilan tests

| Métrique | Avant Vague 3 | Après Vague 3 |
|---|---|---|
| Tests passants | 194 | 194 |
| Tests échoués | 9 (pré-existants) | 9 (mêmes) |
| Tests skipped | 4 | 4 |
| Erreurs | 1 | 1 |
| **Régression** | - | **0** |

## Risques et mitigations

### Taille du corpus dans Redis
Pour 10 000 chunks × ~1KB = 10MB par tenant. Acceptable pour PME B2B. Si un client a 100 000 chunks, on aura 100MB dans Redis. À documenter comme limite. Mitigation : on ne stocke que `text` (raw chunk pour BM25) + `tenant_id` + `filename`, pas `page_content` (déjà dans Qdrant).

### Concurrence write/read
Si worker A écrit pendant que worker B lit, B peut lire une version à moitié écrite. Mitigation : `INCR` est atomic, et on write corpus BEFORE incr version. Quand B voit version N+1, le corpus N+1 est déjà en place.

### Redis restart avec perte de données
Si Redis redémarre sans persistence, `bm25:version:{tenant_id}` = None. Le premier worker qui s'en rend compte fallback sur fichier local, puis réécrit dans Redis au prochain `index_data`. OK.

### Cold start
Au démarrage, `_bm25_versions` est vide. Le premier `_get_bm25_for_tenant` fait un GET Redis. Si Redis a déjà les données (warm), on charge depuis Redis. Si Redis est vide (cold start), on fallback sur fichier local, puis le prochain `index_data` va peupler Redis. OK.

### Race entre 2 workers qui rebuild le même tenant
Déjà protégé par `_bm25_lock` (double-check lock pattern). OK.

## Ce qui reste à faire

### Vague 4 (à planifier)
- Bug 4 : JWT vérifié via appel réseau Supabase -> décoder le JWT localement avec JWKS Supabase (~1 jour)
- Bug 3C : Lock fichier _is_first_worker() - à revisiter seulement si passage en multi-replica (warning optionnel à ajouter)
- Bug 5 : Fuite mémoire caches par tenant - LRU eviction (~1h)
- Bug 6 : Supprimer `_ensure_tenants_table` dead code (exec_sql pattern) - à faire dans P2 packaging

### Tests en échec (9 pré-existants, à régler dans une vague dédiée)
- 5 code bugs : messages FR->EN, `fichier`/`filename` metadata key mismatch, `os.scandir` behavior change, `QUERY_EXPANSION_ENABLED` default value
- 4 test bugs : assertions outdated (manque kwargs dans assert_called_once_with)

### P2 Packaging (à planifier)
- README rewriting (Oracle LoreKeeper -> RABELIA)
- LICENSE (MIT ou commercial)
- Purge fichiers embarrassants (docs/EXAM_REVIEW.md, frontend/dist/, frontend/design-canvas.jsx, etc.)
- Corriger chemins tests dans README

### P3 Robustesse (à planifier)
- CI/CD GitHub Actions
- Pinner requirements.txt
- Facturation tokens réels (usage_metadata LangChain)
- Cache des assets en prod (max-age=31536000, immutable)
- Suppression complète RGPD

## Notes d'implémentation

### Pourquoi sync Redis plutôt qu'async ?
Cohérent avec `run.py._get_redis()` déjà existant (sync). Les appels GET/SET Redis sont ~1ms, négligeables vs la construction BM25Okapi (~50ms). Évite aussi la complexité de mixer sync/async dans le code d'ingestion qui est majoritairement sync.

### Pourquoi pas de pub/sub ?
Le récap proposait pub/sub + polling 30s. J'ai simplifié à polling 30s uniquement (en fait : check à la demande throttlé à 30s, pas un vrai thread de polling). Raisons :
- Le déploiement actuel est single-container avec 2 workers Gunicorn. Les 2 workers partagent déjà le disque.
- Le pub/sub serait utile seulement en multi-replica, ce qui n'est pas le cas aujourd'hui.
- ~200 lignes de code pour un cas qui n'existe pas encore. À ajouter plus tard si passage en multi-replica.
- Le polling 30s couvre le cas "message pub/sub perdu" (Redis restart, worker déconnecté).

### Pourquoi MULTI_TENANT plutôt que APP_ENV=production ?
Le récap utilisait `APP_ENV=production`. J'ai préféré `MULTI_TENANT=true` car :
- Sémantique plus claire : la contrainte est sur le multi-worker/multi-replica, pas sur "production"
- Un déploiement single-tenant en production (1 worker) peut encore utiliser Qdrant local
- `MULTI_TENANT` est déjà utilisé par `start.sh` (T12 fix), donc cohérent
- Évite de coupler le check à "production" qui peut vouloir dire autre chose selon le context

### Pourquoi TTL 7 jours sur les keys Redis BM25 ?
- Generous : un tenant actif re-indexe quotidiennement via le watcher, donc la key est refreshée souvent
- 7 jours évite la croissance non-bornée si un tenant est supprimé (ses keys BM25 resteraient sinon pour toujours)
- Si un tenant redevient actif après >7 jours d'inactivité, le prochain `index_data` va re-peupler Redis
- Acceptable : la fenêtre de 7 jours est bien plus longue que n'importe quelle période d'inactivité raisonnable pour un tenant B2B actif

### Pourquoi `invalidate_bm25_cache()` clear aussi `_bm25_versions` ?
Sans ça, après un `_save_bm25_corpus()` local (qui appelle `invalidate_bm25_cache`), le worker qui vient d'écrire devrait attendre 30s avant de re-checker Redis et voir sa propre écriture. En clearant `_bm25_versions`, le prochain `_get_bm25_for_tenant` force un GET Redis immédiat, qui retourne la version qu'on vient d'INCR, donc le worker re-build son index tout de suite. Comportement attendu par l'opérateur : "j'upload un fichier, je cherche, le fichier est là".
