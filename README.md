# Software factory

Software factory multi-agents minimale. Des **phases amont** inspirées de BMAD (analyse, PRD,
UX, architecture) produisent chacune un document relu ; un **planner** découpe ensuite l'objectif
en tâches, des **coders** les implémentent en parallèle, un **reviewer** juge chaque document,
chaque plan et chaque diff. Les agents (CLI `claude`, `codex`, …) ne touchent jamais à l'état ni à l'historique
git : des **superviseurs déterministes** s'en chargent, selon des règles appliquées dans le code.

Python ≥ 3.11, aucune dépendance.

## Installation

```bash
pip install -e .        # fournit la commande `factory`
# ou, sans installation :
python -m factory --help
```

## Utilisation

Dans le dépôt cible (au moins un commit) :

```bash
cp $(python -c 'import factory,os;print(os.path.dirname(factory.__file__))')/defaults/goal.example.md GOAL.md
# rédiger GOAL.md, puis le commiter : les worktrees partent des commits
git add GOAL.md && git commit -m "goal"

factory init --goal GOAL.md      # fige la config dans .factory/, crée la branche d'intégration et la 1re tâche
                                 #   --phases prd,architecture : seulement ces phases ; --phases none : directement le plan
factory up [--roles coder=2,reviewer=1]  # lance les superviseurs du [pool] qui ne tournent pas déjà
                                 #   (ou `factory agent <rôle> --id <id>` par terminal)
factory stop [--role R…|--id X…] [--after-task]  # arrêt propre (agent coupé, tâche rendue sans perdre d'essai)
factory doctor [--probe]         # la machine et les outils conviennent-ils ? (aussi lancé par `up`)
factory status [--graph]         # suivi : ce qu'attend chaque tâche ; --graph : niveaux, chemin critique
factory log [-f] [--id coder-1] [-n 50]  # journal des superviseurs et de `up` (.factory/supervisors.log)
factory proceed <phase|P1>       # barrière humaine : valider une phase ou le plan, lancer l'étape suivante
factory revise <phase|P1> --note "…"  # barrière humaine : faire retoucher au lieu de valider
factory unblock <tâche> --note "…"  # remettre une tâche BLOCKED en TODO (tentatives remises à zéro)
factory release <tâche> [--to work|review|approved]  # rendre une tâche sans compter sa tentative (cause extérieure)
factory resume <tâche>           # traiter le résultat écrit par l'agent d'un superviseur mort
factory note <tâche…>|--all-pending|--global -m "…" [--restart]  # consigne humaine
factory unpause [provider…]      # lever la pause d'un provider avant sa reprise annoncée
factory recheck                  # relancer les checks finaux après les avoir corrigés à la main
factory errors [-v] [--family projet|agent|environnement|factory] [--task …]  # incidents à corriger
factory reconfigure --config F [--dry-run]  # remplacer la config figée (providers, modèles, pool, contrats…)
factory sync-base [<ref>] [--force]  # merger la branche courante dans l'intégration (vérifiée)
factory clean [--integration] [--force [--discard-integration]]   # fin de run : worktrees, branches, archive
```

### Checks : capteurs du projet, barrières de la factory

Les capteurs (lint, typage, tests et couverture, semgrep, dependency-cruiser, jscpd…) sont
**définis dans le projet**, idéalement orchestrés par [lefthook](https://lefthook.dev) ou un
`Makefile` : l'humain, la CI et la factory lancent la même chose. La factory n'en connaît que les
commandes, à trois niveaux :

| Clé | Quand | Échec |
|---|---|---|
| `checks` | chaque tâche code, avant revue (obligatoire, sauf `init --no-checks`) | tâche renvoyée à son coder |
| `integration_checks` | après chaque merge, dans l'intégration (défaut : `checks`) | **merge annulé**, tâche renvoyée : l'intégration reste verte |
| `final_checks` | une fois tout mergé, avant « Objectif terminé » | tâche `final-N` créée pour corriger (au plus `max_attempts`), puis `factory recheck` |

```toml
[factory]
checks = "lefthook run pre-commit --all-files"   # capteurs rapides
integration_checks = "lefthook run pre-commit --all-files"
final_checks = "lefthook run pre-push"           # e2e (playwright), audit des dépendances
```

Le superviseur commite avec `--no-verify` : les hooks git du projet ne se déclenchent jamais
d'eux-mêmes, il les appelle explicitement. L'agent reçoit la commande et la lance avant de finir ;
le superviseur la relance ensuite et ne se fie qu'à son code de retour.

### Revues en série

Plusieurs rôles reviewer peuvent relire le même type de tâche, **chacun son tour** :

```toml
[roles.security]
kind = "reviewer"
works_on = ["code"]
provider = "codex"                 # un autre modèle que l'auteur
contract = "contracts/security.md"

[reviews]
code = ["reviewer", "security"]    # défaut : tous les reviewers du type, dans l'ordre de déclaration
```

Le plan peut **ajouter** des relecteurs à une tâche (`"reviews": ["security-auditor"]`) : c'est
ainsi que les tâches sensibles passent par l'auditeur de sécurité (rôle `security-auditor`, skill
[security-audit](https://github.com/cloudflare/security-audit-skill) de Cloudflare, MIT), sans payer
un audit sur chaque tâche. Le reviewer du plan vérifie qu'aucune tâche sensible n'est oubliée.

Un relecteur peut recevoir la sortie d'**outils de revue** lancés par le superviseur avant lui
(`inputs`, par type de tâche). Exemple avec [Open Code Review](https://open-codereview.ai) :

```toml
[roles.reviewer]
inputs = { code = ["ocr review --from {base} --to HEAD --format json --audience agent"] }
inputs_env_allow = ["OPENROUTER_API_KEY"]   # seuls secrets transmis à ces commandes
```

Côté `ocr`, ne mettez pas de `api_key` dans `~/.opencodereview/config.json` : il lit
`OPENROUTER_API_KEY` dans l'environnement (fourni par le `.env` du projet), et n'interprète pas
`"$OPENROUTER_API_KEY"` écrit dans sa config (envoyé tel quel → 401). Vérifiez avec `ocr llm test`.

L'outil tourne à chaque revue, quoi que l'agent décide ; le reviewer confirme ou écarte chacune de
ses remarques. Un échec de l'outil n'arrête pas la revue (erreur `review_input_failed`).

Une tâche n'est mergée qu'une fois approuvée par tous. Un rejet la renvoie à son auteur, et sa
tentative suivante repasse **toutes** les revues (le code a changé). Chaque relecteur voit les
approbations précédentes de la même tentative, comme contexte.

### Remarques mineures

Un relecteur qui approuve peut lister des remarques `minor` : elles ne bloquent pas le merge, mais
elles sont gardées. Seules comptent celles des approbations de la tentative mergée.

```bash
factory findings              # numérotées, toutes tâches mergées (-v : texte complet ; --open : sans suivi)
factory followup 3 5 --note "garder le correctif minimal"
factory findings --dismiss 1 4 --note "doublon de #3"   # écarter sans tâche, raison obligatoire
```

`followup` crée une tâche de code `followup-N` avec les remarques choisies. Les relecteurs qui les ont
soulevées la revoient, et les checks finaux repassent : l'objectif est rouvert. `--dismiss` clôt
une remarque sans tâche (doublon, déjà corrigée, risque accepté), avec sa raison. `factory status`
signale les remarques encore ouvertes : ni confiées à un suivi, ni écartées.

Le numéro d'une remarque lui est donné à son apparition (merge, audit) et ne change plus, quel que soit
l'ordre dans lequel les tâches se mergent ; suivis et écarts sont enregistrés par une empreinte de la
remarque (tâche, tentative, relecteur, fichier, texte), jamais par sa position. Un état écrit par une
version antérieure est migré à la première écriture : chaque décision est rejouée contre les numéros
affichés au moment où elle a été prise, et un événement liste les remarques rouvertes (affichées à tort
comme traitées) ou refermées.

### Audit de sécurité final

Une fois tout mergé et les checks finaux au vert, le superviseur du rôle `security-auditor` lance le
skill `security-audit` en mode « full audit » sur la branche d'intégration (`[security_audit]`, profil
`quick` par défaut).

- **Lecture seule, sans exécuter le code** : il n'y a pas de bac à sable. Ce qui ne s'établit pas à la
  lecture devient un résultat « à valider ». Rien ne merge pendant l'audit.
- **Outils** (`inputs`) : semgrep, gitleaks, `ocr scan`… lancés par le superviseur avant l'audit ;
  leur sortie est donnée à l'auditeur comme pistes à vérifier.
- **Contrôle du rapport** : le superviseur relance les validateurs du skill (`validate`). Un rapport
  invalide, un timeout ou un fichier suivi modifié comptent comme une tentative ratée.
- **Le rapport est conservé** dans `.factory/audit/run-N/` (`REPORT.md`, `findings.json`…).
- **Les résultats rejoignent `factory findings`** (failles confirmées avec leur gravité, points à
  valider). Rien n'est corrigé automatiquement : vous triez avec `factory followup` ou
  `--dismiss`, puis `factory proceed audit`. Une tâche de suivi est revue par l'auditeur.
- `factory audit` relance un audit, après des corrections ou un échec définitif.

### Secrets

Les variables secrètes (`*_API_KEY`, `*_TOKEN`, `*_SECRET`, `*_PASSWORD`, `AWS_*`, `OPENROUTER_*`…,
voir `secret_env`) sont retirées de l'environnement des agents **et des checks**, qui exécutent du
code écrit par les agents. Chaque provider ne garde que celles dont sa CLI a besoin (`env_allow`,
ex. `CLAUDE_CODE_OAUTH_TOKEN` pour claude).

Les secrets d'un projet vont dans **`<projet>/.env`** :

```bash
cp .env.example .env && chmod 600 .env   # .env.example est créé par `factory init`
```

- Seul le **superviseur** lit `.env`, à son démarrage. Une variable déjà définie dans le shell l'emporte.
- Le filtrage ci-dessus s'applique ensuite : les agents et les checks n'en reçoivent rien, les
  outils de revue seulement ce que liste `inputs_env_allow`.
- `factory init` exclut `.env` de git (`.git/info/exclude`) et refuse de démarrer si `.env` est suivi.
- `.env` est toujours protégé (`protected`) : une tâche qui le modifie est rejetée.
- La lecture de `.env` est refusée aux agents claude (`deny_read_args`, une règle `Read(//…/.env)`).
  C'est un garde-fou, pas une barrière : les agents tournent sous votre compte, un `cat` en shell le
  lirait encore. Utilisez des clés dédiées, avec un plafond de dépense.

### De l'architecture aux capteurs

Avec la phase `architecture`, les capteurs du projet découlent de la conception :

1. L'architecte reçoit les commandes de checks de la factory et écrit deux sections obligatoires,
   repérées par des marqueurs vérifiés par le superviseur (`required_markers`) :
   - `<!-- factory:verification -->` : ce que lance chaque commande (lint, typage, tests et
     couverture, semgrep, jscpd, e2e…), avec seuils et fichiers de config ;
   - `<!-- factory:import-rules -->` : les frontières entre composants en règles vérifiables
     (dependency-cruiser, import-linter), chacune avec sa raison et le chemin autorisé, qui devient
     le message d'erreur reçu par l'agent fautif.
2. Le planner en fait la **première tâche** : elle installe les capteurs avec `allow_protected` sur
   leurs fichiers de config, et toutes les autres en dépendent.
3. Ensuite, ces fichiers sont protégés : les tâches suivantes doivent passer les capteurs, pas les modifier.

Projet existant à faible couverture ou forte duplication : mesurer sur les lignes modifiées
(`diff-cover`, jscpd sur le diff) et interdire toute baisse globale, plutôt qu'un seuil global
qui échoue d'emblée.

### Anti-contournement

Face à un capteur rouge, un agent pressé peut affaiblir le capteur au lieu de corriger le code.
La factory l'en empêche mécaniquement :

- **Chemins protégés** (`[factory] protected`) : la configuration des checks (lefthook, CI, linters,
  seuils…). Une tâche qui en modifie un est renvoyée, sauf si le plan l'y autorise (`allow_protected`,
  jugé par le reviewer du plan et affiché avant `proceed`). Les tâches `final-N` n'ont jamais ce droit.
  Tout chemin accordé ainsi à une tâche devient protégé pour toutes les autres : les capteurs
  propres au projet (scripts de vérification, règles d'imports) installés par la tâche de squelette
  ne peuvent plus être affaiblis ensuite.
- **Suppressions** (`[factory] suppressions`) : `# noqa`, `# type: ignore`, `eslint-disable`,
  `@ts-ignore`, `nosemgrep`, exclusions de couverture, tests `skip`/`only`… ajoutés par la tâche sont
  détectés dans le diff (hors chaînes de caractères et docstrings : un outil qui *gère* ces marqueurs
  n'en ajoute pas). `review` (défaut) : listés au reviewer, qui exige une raison écrite à côté ;
  `reject` : tâche renvoyée.
- **Formatage** (`[factory] format`) : appliqué par le superviseur avant le commit, jamais un motif de
  rejet. L'agent n'a pas à s'en occuper.

### Phases amont

Par défaut, un run enchaîne :

| Phase | Rôle | Document | Barrière par défaut |
|---|---|---|---|
| `analysis` | analyst | `docs/factory/brief.md` : intention, existant, contraintes, hypothèses | auto |
| `prd` | pm | `docs/factory/prd.md` : exigences numérotées `FR…`/`NFR…`, critères, hors périmètre | **manuelle** (le quoi) |
| `ux` | ux-designer | `docs/factory/ux.md` : parcours, écrans/commandes, états, accessibilité (GUI, CLI ou API) | auto |
| `architecture` | architect | `docs/factory/architecture.md` : composants, interfaces, données, choix, tests | **manuelle** (le comment) |
| `plan` (P1) | planner | tâches code, chacune rattachée aux `FR…` qu'elle livre | **manuelle** |

Chaque phase est une tâche comme les autres : worktree, revue, circuit breaker, merge dans
l'intégration. Ses documents sont transmis aux phases suivantes, au plan et à chaque tâche code
comme **entrées approuvées** (champ `inputs`) : les agents doivent les suivre, ou se déclarer `blocked`.

- **Règle mécanique** : une phase ne modifie que des fichiers sous `[pipeline] docs_dir`, et son
  document doit exister et ne pas être vide. Sinon, la tâche est renvoyée à son agent (`invalid_result`).
- **Barrières** : `gate = "manual" | "auto"` par phase, `[transitions] plan_to_code` pour le plan.
  À une barrière manuelle, l'humain lit le document puis `proceed` ou `revise --note`.
  `revise` n'est plus possible une fois l'étape suivante lancée.
- **Questions bloquantes** : un agent qui ne peut pas trancher sans changer le périmètre répond
  `blocked` avec ses questions ; l'humain répond par `factory unblock <phase> --note "…"`.
- **Petits objectifs** : `--phases none` reproduit l'ancien flux (plan puis code), `--phases architecture`
  garde seulement l'architecture, etc. Les phases et leurs rôles se déclarent dans la config
  (`[phases.<nom>]`, `[roles.<nom>]`).
- Les documents sont mergés avec le code : ils restent dans le dépôt comme trace des décisions.

### Skills par rôle

Le contrat d'un rôle est injecté à chaque appel : il porte les règles, et doit rester court.
Le savoir-faire long (design system, framework, recettes de test, gabarits) va dans des
**skills**, que l'agent ne lit que lorsqu'il en a besoin :

```toml
[providers.claude]
command = ["claude", "-p", "--permission-mode", "auto"]
skills_flag = "--plugin-dir"          # charge un dossier de skill pour la session

[roles.ux-designer]
contract = "contracts/ux-designer.md"
skills = ["skills/ui-design"]         # dossiers contenant un SKILL.md, relatifs à la config
```

`factory init` copie les skills dans `.factory/` (sans `.git` ni `node_modules`) : un run garde
les mêmes skills même si leurs sources changent. Un skill qui a des dépendances est installé
par `init` dans sa copie figée (`[skills_setup]`), jamais par les agents ; un échec arrête l'init.

#### CLI sans option de skill : opencode

`opencode run` (V2) n'a ni option de skill ni option de permission : tout passe par sa configuration. Avec
`adapter = "opencode"` sur le provider, la factory écrit avant chaque appel `.factory/opencode/<rôle>/opencode.json`
— un agent `factory-<rôle>` et les skills figés du rôle (clé `skills`) — et lance la CLI avec
`OPENCODE_CONFIG_DIR` vers ce dossier, `--standalone` (le service d'arrière-plan ignorerait cette variable)
et `--agent factory-<rôle>` (sauf si la commande en a déjà). Les règles de l'agent, appliquées en dernier :
lecture et écriture de `.env` refusées (par défaut opencode *demande*, et `--auto` accepte), outil
`question` refusé (personne ne répond : l'agent attendrait le timeout), skills refusés sauf ceux du rôle.
`roles.*.skills` reste la seule source ; le projet n'a besoin ni d'`opencode.json` ni de `.opencode/skills`.

```toml
[providers.opencode-coder]
command = ["opencode", "run", "--auto", "-m", "openrouter/deepseek/deepseek-v4.1-flash-1017"]
env_allow = ["OPENCODE_*", "OPENROUTER_*"]
adapter = "opencode"
resume_args = ["--continue"]
```

Réglages non interactifs par CLI : claude `-p` (et `deny_read_args` pour `.env`) ; opencode `run --auto` avec
l'adaptateur ; codex `exec`. `factory doctor` signale un provider qui n'a aucun moyen de refuser la lecture
de `.env`, et `doctor --probe` vérifie qu'il répond.

Fournis par défaut : **`ux-mockups`** pour `ux-designer`. Pour une interface graphique, la phase UX
produit en plus de la spec des maquettes HTML/CSS statiques de chaque écran et de chaque état
(`docs/factory/ux/mockups/`), avec le contenu réel. Elles sont relues, mergées, et servent de
référence visuelle au plan, aux coders et au reviewer.

Les agents disposent d'un dossier de brouillon `.factory-scratch/` (captures, films, essais), exclu de git.

Fourni aussi : **`frontend-design`** ([anthropics/skills](https://github.com/anthropics/skills),
Apache 2.0, copié tel quel ; provenance dans `SOURCE.md`) pour `ux-designer` et `coder` : direction
visuelle d'une interface (palette, typographie, mise en page) qui évite le rendu « généré par défaut ».
Le designer en fixe les tokens dans la spec ; les coders les appliquent.

`factory clean` supprime les worktrees et les branches `factory/task/*`, archive l'état, les logs
et les erreurs dans `.factory-runs/<date>/` (ignoré par git), et libère le projet pour un nouvel
`init`. Il refuse un run non terminé (sauf `--force`, qui signale le travail non mergé abandonné).
`--integration` supprime aussi la branche d'intégration, seulement si elle est déjà mergée.

### Erreurs

Chaque incident est enregistré dans `.factory/errors/` (un JSON par incident) avec son type,
sa **famille** et où chercher la correction :

| Famille | Types | On corrige… |
|---|---|---|
| `projet` | `checks_failed`, `agent_blocked`, `merge_conflict` | la spec, le plan ou le code (`factory unblock --note`) |
| `agent` | `timeout`, `invalid_result`, `invalid_review` | la taille des tâches ou les contrats, si ça se répète |
| `environnement` | `environment`, `provider_unavailable`, `rate_limited` | la machine ou la config (`post_worktree`, `[providers]`), ou attendre la fin d'une limite du fournisseur |
| `factory` | `supervisor_crash` | le code de la factory (traceback incluse) |

Les rejets du reviewer ne sont pas des erreurs : ils restent dans le `feedback` de la tâche.
Un plantage du superviseur ne l'arrête pas : l'incident est enregistré et la tâche rendue.
Un agent arrêté par la limite de son fournisseur (quota, « rate limit », 429…) ne coûte ni essai ni
revue invalide : la tâche est rendue telle quelle et le provider est mis en pause pour **tous** ses
superviseurs jusqu'à la réinitialisation annoncée par la CLI (« Resets at … », « resets 1:30pm (UTC) »,
plafonnée à 12 h), ou `rate_limit_pause_minutes` si elle n'en annonce pas ; `factory status` l'affiche.
Un seul incident est donc enregistré par limite atteinte ; `factory errors` regroupe de toute façon
les répétitions consécutives (`-v` les détaille). `factory agent --once` sort alors avec le code 5.
Le log complet de chaque appel d'agent est dans `.factory/logs/`.

### Démarrer, arrêter, reprendre

Un superviseur par identifiant : `.factory/agents/<id>.json` le décrit (tâche, pid de l'agent) tant qu'il
tient le verrou `<id>.lock`, libéré par le noyau à sa mort. Un second `factory agent … --id coder-1` est
refusé ; `factory up` ne lance que les identifiants absents (relancer un superviseur mort, ou en ajouter
avec `--roles coder=3`). `factory status` liste les superviseurs avec ce qu'ils font, agent ou non
(installation, checks, merge, attente d'un créneau ou du verrou de merge, pause du provider), et signale
ceux morts sans s'arrêter. `factory up` et chaque superviseur écrivent aussi leurs messages dans
`.factory/supervisors.log` (rotation à 20 Mo, archivé par `clean`), quelle que soit la redirection du
terminal : `factory log -f` les suit.

- **Arrêt** (Ctrl-C, SIGTERM, SIGHUP d'un terminal ou d'une session tmux fermés, `factory stop`) : l'agent en
  cours et tout son groupe de processus sont arrêtés, la tâche est rendue sans compter d'essai (son travail
  partiel est commité dans sa branche). Si l'agent avait fini, le traitement de son résultat (checks, revue,
  merge) se termine d'abord ; un second signal l'interrompt, le résultat est alors gardé pour la reprise.
  `factory stop --after-task` laisse finir la tâche en cours.
- **Reprise** : au démarrage, un superviseur arrête l'agent qu'un prédécesseur du même identifiant a laissé
  tourner (mort par `kill -9`, machine saturée…), puis traite le résultat qu'il a écrit, ou rend la tâche.
  `factory up` relance après 10 s un superviseur mort (au plus 5 fois par heure) ; entre-temps, les autres
  superviseurs rendent ses tâches sans compter d'essai, sans attendre le bail (sauf celles dont l'agent a
  écrit son résultat : traité à son redémarrage, ou par `factory resume`).
- Checks, outils de revue et `post_worktree` tournent eux aussi dans leur propre groupe de processus :
  un timeout ou un arrêt tue aussi leurs enfants (serveurs, navigateurs).

### Ressources de la machine

`factory doctor` vérifie avant le run : mémoire disponible au regard du pool (≈ 0,5 Go par agent, 1,5 Go
par installation simultanée, 0,8 Go par check simultané), swap, processeurs et charge, disque ; les CLI des
providers utilisés et leur version ; les programmes appelés par `checks`, `integration_checks`,
`final_checks`, `format`, `post_worktree` et les outils de revue et d'audit. `--probe` fait en plus un court
appel réel à chaque provider (démarrage, quota, crédits). `factory up` le lance et refuse de démarrer sur une
erreur bloquante (CLI ou outil des checks introuvable, disque plein ; `--skip-doctor` pour passer outre) ;
`factory init` en affiche les avertissements ; `factory status` signale une mémoire disponible insuffisante.

- **Installations et checks limités** : `max_parallel_installs` (défaut 1) `post_worktree` à la fois, dans
  les worktrees des tâches comme dans l'intégration ; `max_parallel_checks` (défaut : sans limite) pour
  `checks`, `integration_checks` et `final_checks`. Les autres attendent leur tour.
- **Installation tuée** (code 137, `Killed`, mémoire ou disque saturés, timeout) : le worktree à moitié
  installé est supprimé (branche gardée), la tâche rendue sans compter d'essai, le superviseur fait une pause
  de 5 min ; au bout de `max_attempts` fois, BLOCKED. Un autre échec de `post_worktree` bloque la tâche.
- **Intégration** : `post_worktree` n'y est relancé que si les fichiers de dépendances ont changé depuis la
  dernière installation réussie (`post_worktree_inputs`, défaut : package.json, lockfiles, pyproject.toml…).
- **Ports** : chaque superviseur a un emplacement `FACTORY_SLOT` et une plage `FACTORY_PORT_BASE` …
  `+ FACTORY_PORT_SPAN - 1` (`port_base`, `port_span`), exportés aux agents, checks et `post_worktree` ;
  les contrats demandent aux agents et à l'architecte d'en dériver tout port de test.
- **Agent sorti sans fichier résultat** (code 0) : relancé une fois dans sa session (`resume_args` du
  provider, ex. `["--continue"]`) avec un prompt court qui ne demande que le résultat. Sans `resume_args`,
  la tentative compte.
- **CLI qui n'a pas démarré** (« did not start within », ECONNREFUSED, ou sortie muette en moins de 60 s) :
  tâche rendue sans compter d'essai ni de revue invalide, superviseur en pause 2, 4, 8… min (erreur
  `agent_start_failed`).

### Faire évoluer un run

- `factory reconfigure --config <fichier>` remplace la configuration figée : validée et figée à part
  (contrats, skills et leur installation) avant de remplacer l'ancienne, gardée dans
  `.factory/config-history/`. `--dry-run` montre les changements. Les superviseurs la relisent entre deux
  tâches ; un agent en cours finit avec l'ancienne ; un superviseur dont le rôle a disparu s'arrête.
  Refusé pour ce sur quoi le run est bâti : branche d'intégration, `docs_dir`, phases.
- `factory sync-base [<ref>]` merge la branche courante (ou `<ref>`) dans l'intégration sous le verrou de
  merge, réinstalle si les dépendances ont changé et relance `integration_checks` ; un conflit ou un échec
  annule tout. Les tâches la reçoivent à leur prochaine tentative. Une branche qui commite des chemins
  d'environnement (`node_modules/`, `.venv/`, `venv/`, `__pycache__/` ou ce que l'intégration ignore) est
  refusée sans `--force` : elle remplacerait les installations de l'intégration. Une tâche qui en commite
  est renvoyée à son agent.
- `factory clean --force --discard-integration` abandonne aussi la branche d'intégration non mergée (sa
  ref reste sous `refs/factory-archive/<date>`, notée dans l'archive). `clean` refuse tant que des
  superviseurs tournent, et `init` avertit s'il réutilise une intégration contenant un ancien run.

### Interventions humaines

Aucune ne demande d'éditer `.factory/state.json` ; chacune est journalisée (`by: human`) dans les événements.

- `factory release <tâche>` : une tâche a échoué pour une cause qui n'est pas la sienne (machine saturée, npm
  tué, superviseur mort). IN_PROGRESS → TODO et REVIEWING → TO_REVIEW, refusé tant que son superviseur tourne
  (`factory stop` la rend lui-même). Une tâche BLOCKED repart en TODO (`--to work`), en revue de son travail
  déjà soumis (`--to review`, après des revues invalides par exemple) ou en APPROVED (`--to approved` : toutes
  les revues de la tentative avaient approuvé, le merge est retenté). La tentative en cours n'est pas comptée.
  Après un échec de `post_worktree`, le worktree est supprimé (branche gardée) pour être recréé et réinstallé ;
  `--fresh-worktree` le force.
- `factory resume <tâche>` : l'agent d'un superviseur mort a écrit son résultat ; la commande le traite
  (checks, soumission en revue) comme le ferait ce superviseur à son redémarrage. `release` refuse de jeter
  ce résultat sans `--drop-result`.
- `factory note` : une consigne pour des tâches précises ou toutes celles en attente (`--all-pending`), lue
  par l'agent et les reviewers comme une instruction impérative. `--global` l'écrit dans `.factory/notes.md`,
  ajouté à chaque prompt du run, tâches futures comprises (le fichier peut aussi être édité à la main).
  `--restart` coupe l'agent en cours sur ces tâches (SIGUSR1 à son superviseur) : il repart aussitôt avec la
  consigne, sans compter la tentative interrompue.
- `factory unpause [provider…]` : crédits rechargés ou abonnement changé avant la reprise annoncée.

## Fonctionnement

- **Machine à états** (`factory/tasks.py`) : `TODO → IN_PROGRESS → REVIEWING → MERGED`,
  avec `BLOCKED` ; toute transition non listée est refusée.
- **Blackboard** (`.factory/state.json`) partagé sous verrou de fichier.
- **Worktree git par tâche** (`.factory/worktrees/<id>`, branche `factory/task/<id>`), supprimé dès le
  merge (la branche reste ; `keep_merged_worktrees = true` pour les garder).
- **Fichier résultat** `.factory-result.json` écrit par l'agent et validé par le
  superviseur ; un résultat invalide ne change jamais l'état.
- **Garde-fous** : bail (`lease_minutes`) pour les agents plantés, circuit breaker
  (`max_attempts`) vers `BLOCKED`, `checks` mécaniques avant revue, modifications du
  reviewer jetées.
- **Contrats** (`factory/defaults/contracts/`) : `CORE.md` (invariants communs) + un contrat par rôle
  (analyst, pm, ux-designer, architect, planner, coder, reviewer).

Configuration : `factory/defaults/factory.toml` (commentée). `factory validate --config <fichier>` la vérifie.

## Tests

```bash
python -m unittest discover -s tests
```

Le test de bout en bout utilise un faux agent (`tests/fake_agent.py`), sans LLM.
