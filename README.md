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
factory up                       # lance les superviseurs du [pool] (ou `factory agent <rôle>` par terminal)
factory status                   # suivi
factory proceed <phase|P1>       # barrière humaine : valider une phase ou le plan, lancer l'étape suivante
factory revise <phase|P1> --note "…"  # barrière humaine : faire retoucher au lieu de valider
factory unblock <tâche> --note "…"  # remettre une tâche BLOCKED en TODO
factory errors [-v] [--family projet|agent|environnement|factory] [--task …]  # incidents à corriger
factory clean [--integration] [--force]   # fin de run : worktrees, branches, archive
```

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

### Fin de run

Le résultat est mergé dans la branche `factory/integration`, déjà ouverte dans le worktree
`.factory/worktrees/_integration` : git refuse donc de la `checkout` ailleurs, ce n'est pas
nécessaire. Depuis votre branche :

```bash
git diff HEAD...factory/integration     # relire
git merge factory/integration           # intégrer
factory clean --integration             # ranger
```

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
| `environnement` | `environment`, `provider_unavailable` | la machine ou la config (`post_worktree`, `[providers]`) |
| `factory` | `supervisor_crash` | le code de la factory (traceback incluse) |

Les rejets du reviewer ne sont pas des erreurs : ils restent dans le `feedback` de la tâche.
Un plantage du superviseur ne l'arrête pas : l'incident est enregistré et la tâche rendue.
Le log complet de chaque appel d'agent est dans `.factory/logs/`.

## Fonctionnement

- **Machine à états** (`factory/tasks.py`) : `TODO → IN_PROGRESS → REVIEWING → MERGED`,
  avec `BLOCKED` ; toute transition non listée est refusée.
- **Blackboard** (`.factory/state.json`) partagé sous verrou de fichier.
- **Worktree git par tâche** (`.factory/worktrees/<id>`, branche `factory/task/<id>`).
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
