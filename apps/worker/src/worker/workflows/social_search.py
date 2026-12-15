"""Workflows de recherche et vérification de comptes sociaux par lots.

- social-profile-search (parent): lit les cibles dans le Google Sheet; TikTok et les
  pages Facebook sont recherchés PAR LOT (respectivement clockworks et memo23,
  ~100 mots-clés par run, attribution par search_query) avec repli individuel par
  cible si le lot échoue; les autres plateformes sont traitées par le workflow enfant;
  dashboard de suivi dans le Sheet.
  Facebook: facebook_search_type = "pages" | "profiles" | "both"; en mode "both",
  les organizations sont cherchées comme PAGES (memo23) et les personnes comme
  PROFILS (patient_discovery).
  Plateformes vides = mode préparation: crée les onglets results/dashboard, aucune recherche Apify.
- process-target (enfant): recherche sur chaque plateforme via Apify (sauf lignes
  pré-cherchées par le parent), vérifie la pertinence, écrit les résultats et l'état.
"""
from datetime import datetime, timedelta

import mistralai.workflows as workflows
from pydantic import BaseModel, ConfigDict

from .models import (
    BATCHED_PLATFORMS,
    CSV_HEADERS,
    DASHBOARD_HEADERS,
    FACEBOOK_SEARCH_TYPES,
    VALID_PLATFORMS,
    BatchSearchParams,
    ProcessTargetParams,
    TargetInput,
    PerPlatformStatus,
)


def _fb_mode(target_type: str, facebook_search_type: str) -> str:
    """Mode de recherche Facebook pour une cible: "pages" ou "profiles".

    - facebook_search_type == "pages": toujours "pages"
    - facebook_search_type == "profiles": toujours "profiles"
    - facebook_search_type == "both": "pages" pour les organizations, "profiles" pour les personnes
    """
    if facebook_search_type == "both":
        return "pages" if target_type == "organization" else "profiles"
    return facebook_search_type


# --------------------------------------------------------------------------
# Activités
# --------------------------------------------------------------------------

@workflows.activity(
    start_to_close_timeout=timedelta(minutes=3),
    retry_policy_max_attempts=3,
)
async def fetch_targets(sheet_name: str, inputs_tab: str) -> list[TargetInput]:
    """Lit l'onglet Inputs du Google Sheet et le résout en TargetInput."""
    from .sheets import find_spreadsheet_id, SheetsClient

    spreadsheet_id = await find_spreadsheet_id(sheet_name)
    sheets = SheetsClient(spreadsheet_id)
    rows = await sheets.read_inputs(inputs_tab)
    targets = []
    for i, row in enumerate(rows, start=2):
        if not row or not row[0].strip():
            continue
        target_id = row[0].strip() or f"row-{i}"
        name = row[1].strip() if len(row) > 1 else ""
        desc = row[2].strip() if len(row) > 2 else ""
        ttype = (row[3].strip() if len(row) > 3 and row[3].strip() else "person").lower()
        if ttype not in ("person", "organization"):
            ttype = "person"
        if name:
            targets.append(TargetInput(target_id=target_id, name=name, description=desc, type=ttype))
    return targets


@workflows.activity(
    start_to_close_timeout=timedelta(minutes=5),
    retry_policy_max_attempts=3,
)
async def prepare_sheet(sheet_name: str) -> dict:
    """Crée les onglets results/dashboard avec en-têtes s'ils manquent (aucune recherche)."""
    import httpx
    from .sheets import SheetsClient, find_spreadsheet_id

    spreadsheet_id = await find_spreadsheet_id(sheet_name)
    sheets = SheetsClient(spreadsheet_id)
    async with httpx.AsyncClient(timeout=300) as client:
        results_tab = await sheets.ensure_tab(client, "Results", list(CSV_HEADERS))
        dashboard_tab = await sheets.ensure_tab(client, "Dashboard", list(DASHBOARD_HEADERS))
    return {"results_tab": results_tab, "dashboard_tab": dashboard_tab}


@workflows.activity(
    start_to_close_timeout=timedelta(minutes=2),
    retry_policy_max_attempts=3,
)
async def fetch_usage_usd() -> float:
    """Coût Apify total engagé ce mois-ci."""
    from .apify_client import get_usage_usd

    return await get_usage_usd()


@workflows.activity(
    start_to_close_timeout=timedelta(minutes=4),
    retry_policy_max_attempts=3,
)
async def search_platform(platform: str, query: str) -> dict:
    """Une recherche de profils sur une plateforme (max 10 résultats, 1 page)."""
    from .apify_client import search_profiles

    return await search_profiles(platform, query)


@workflows.activity(
    start_to_close_timeout=timedelta(minutes=40),
    retry_policy_max_attempts=2,
)
async def search_platform_batch(params: BatchSearchParams) -> dict:
    """Recherche par lot pour une plateforme batchée (mise par le parent).

    Retourne {rows:[{search_query...}], unattributed:int, missing_keywords:[...]}.
    Un lot en échec ne fait PAS échouer le run: il retourne failed=<erreur> et
    les cibles concernées basculent en repli individuel côté parent.
    """
    from .apify_client import search_profiles_batch

    try:
        return await search_profiles_batch(params.platform, params.keywords)
    except Exception as e:  # lot échoué -> repli individuel par cible
        return {
            "rows": [],
            "unattributed": 0,
            "missing_keywords": list(params.keywords),
            "failed": str(e)[:300],
        }


@workflows.activity(
    start_to_close_timeout=timedelta(minutes=2),
)
async def match_accounts(rows: list[dict], target: TargetInput) -> list[dict]:
    """Vérifie la pertinence de chaque compte et remplit la colonne relevant."""
    from .matching import is_relevant

    out = []
    for account in rows:
        account["relevant"] = "TRUE" if is_relevant(account, target) else "FALSE"
        out.append(account)
    return out


@workflows.activity(
    start_to_close_timeout=timedelta(minutes=5),
    retry_policy_max_attempts=4,
)
async def append_results_rows(sheet_name: str, results_tab: str, rows: list[list]) -> None:
    """Écrit les résultats dans l'onglet résultats du Sheet."""
    import httpx
    from .sheets import SheetsClient, find_spreadsheet_id

    spreadsheet_id = await find_spreadsheet_id(sheet_name)
    sheets = SheetsClient(spreadsheet_id)
    async with httpx.AsyncClient(timeout=300) as client:
        await sheets.append_results(client, results_tab, rows)


@workflows.activity(
    start_to_close_timeout=timedelta(minutes=5),
    retry_policy_max_attempts=4,
)
async def upsert_status(sheet_name: str, dashboard_tab: str, row: list) -> None:
    """Écrit une ligne d'état dans le dashboard du Sheet."""
    import httpx
    from .sheets import SheetsClient, find_spreadsheet_id

    spreadsheet_id = await find_spreadsheet_id(sheet_name)
    sheets = SheetsClient(spreadsheet_id)
    async with httpx.AsyncClient(timeout=300) as client:
        await sheets.upsert_dashboard(client, dashboard_tab, row)


# --------------------------------------------------------------------------
# Workflow enfant: traite une cible
# --------------------------------------------------------------------------

@workflows.workflow.define(
    name="process-target",
    workflow_display_name="Traiter une cible",
    workflow_description="Recherche, vérifie et enregistre les comptes sociaux d'une cible.",
)
class ProcessTargetWorkflow:
    @workflows.workflow.entrypoint
    async def run(self, params: ProcessTargetParams) -> dict:
        t = params.target
        statuses: list[PerPlatformStatus] = []
        all_rows: list[list] = []

        for platform in params.platforms:
            # lignes pré-cherchées par le parent (lot youtube/tiktok/facebook pages): pas de recherche
            pre = None
            if params.precomputed_rows:
                pre = params.precomputed_rows.get(platform)
            if pre is not None:
                matched = await match_accounts(rows=pre, target=t)
                for acc in matched:
                    all_rows.append([acc.get(k, "") for k in CSV_HEADERS])
                n_rel = sum(1 for a in matched if a["relevant"] == "TRUE")
                statuses.append(PerPlatformStatus(
                    platform=platform, searched=True,
                    accounts_returned=len(matched), accounts_checked=len(matched),
                    accounts_relevant=n_rel, cost_usd=0.0,
                ))
                continue
            try:
                # LinkedIn: les organisations sont recherchées comme pages entreprise
                # Facebook: "pages" (memo23) ou "profils" (patient_discovery) selon le mode
                search_platform_name = platform
                if platform == "linkedin" and t.type == "organization":
                    search_platform_name = "linkedin_company"
                elif platform == "facebook":
                    mode = params.facebook_search_mode or _fb_mode(t.type, "both")
                    search_platform_name = "facebook_pages" if mode == "pages" else "facebook_profiles"
                result = await search_platform(platform=search_platform_name, query=t.name)
                for row in result["rows"]:
                    row["platform"] = platform
                matched = await match_accounts(rows=result["rows"], target=t)
                for acc in matched:
                    all_rows.append([acc.get(k, "") for k in CSV_HEADERS])
                n_rel = sum(1 for a in matched if a["relevant"] == "TRUE")
                statuses.append(PerPlatformStatus(
                    platform=platform, searched=True,
                    accounts_returned=len(matched), accounts_checked=len(matched),
                    accounts_relevant=n_rel, cost_usd=0.0,
                ))
            except Exception as e:  # une plateforme en erreur ne bloque pas la cible
                statuses.append(PerPlatformStatus(
                    platform=platform, searched=False, error=str(e)[:200],
                ))

        return {
            "target_id": t.target_id,
            "platforms": [s.model_dump() for s in statuses],
            "result_rows": all_rows,
            "total_relevant": sum(s.accounts_relevant for s in statuses),
        }


# --------------------------------------------------------------------------
# Workflow parent: batch complet
# --------------------------------------------------------------------------

class ParentParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sheet_name: str
    inputs_tab: str = "Inputs"
    platforms: list[str]  # vide = mode préparation (création des onglets, aucune recherche)
    facebook_search_type: str = "both"  # pages | profiles | both (pages pour les organizations)
    max_concurrent_targets: int = 5   # cibles (child workflows) en parallèle
    max_concurrent_batches: int = 3  # lots (youtube/tiktok/facebook) en parallèle
    batch_size: int = 100            # mots-clés par run de lot (youtube/tiktok/facebook)
    cleanup_platforms: list[str] = []  # plateformes dont on purge les lignes Results/Dashboard avant tout (ex: results erronés)
    skip_existing: bool = False      # ignorer les cibles déjà présentes dans le Dashboard
    max_targets: int = 0             # limite du nombre de cibles traitées (0 = toutes)
    finalize_only: bool = False      # mode finalisation SANS Apify: dédoublonne Results et
                                     # reconstruit les lignes Dashboard depuis les Results


@workflows.activity(
    start_to_close_timeout=timedelta(minutes=10),
    retry_policy_max_attempts=2,
)
async def finalize_sheet(sheet_name: str, inputs_tab: str) -> dict:
    """Dédoublonne Results et reconstruit le Dashboard depuis les Results (aucun Apify)."""
    import httpx
    from .sheets import SheetsClient, find_spreadsheet_id

    spreadsheet_id = await find_spreadsheet_id(sheet_name)
    sheets = SheetsClient(spreadsheet_id)
    async with httpx.AsyncClient(timeout=300) as client:
        return await sheets.finalize(client, inputs_tab)


@workflows.activity(
    start_to_close_timeout=timedelta(minutes=5),
    retry_policy_max_attempts=2,
)
async def cleanup_platform_rows(sheet_name: str, platforms: list[str]) -> dict:
    """Purge des lignes par plateforme dans Results et Dashboard (aucun appel Apify)."""
    import httpx
    from .sheets import SheetsClient, find_spreadsheet_id

    spreadsheet_id = await find_spreadsheet_id(sheet_name)
    sheets = SheetsClient(spreadsheet_id)
    summary: dict = {}
    async with httpx.AsyncClient(timeout=300) as client:
        for p in platforms:
            summary[f"results_{p}"] = await sheets.purge_platform_rows(
                client, "Results", list(CSV_HEADERS), p
            )
            summary[f"dashboard_{p}"] = await sheets.purge_platform_rows(
                client, "Dashboard", list(DASHBOARD_HEADERS), p
            )
    return summary


@workflows.activity(
    start_to_close_timeout=timedelta(minutes=3),
    retry_policy_max_attempts=3,
)
async def fetch_done_pairs(sheet_name: str) -> list[list]:
    """Paires [target_id, platform] en succès dans le Dashboard (searched=TRUE)."""
    import httpx
    from .sheets import SheetsClient, find_spreadsheet_id

    spreadsheet_id = await find_spreadsheet_id(sheet_name)
    sheets = SheetsClient(spreadsheet_id)
    async with httpx.AsyncClient(timeout=300) as client:
        pairs = await sheets.read_done_pairs(client, "Dashboard")
    return [[tid, plat] for tid, plat in pairs]


@workflows.workflow.define(
    name="social-profile-search",
    workflow_display_name="Recherche de comptes sociaux (batch)",
    workflow_description=("Lit les cibles dans un Google Sheet, recherche les comptes "
                          "sur les plateformes via Apify (tiktok/facebook pages par lot), vérifie "
                          "la pertinence, écrit les résultats et le dashboard de suivi."),
)
class SocialProfileSearchWorkflow:
    @workflows.workflow.entrypoint
    async def run(self, params: ParentParams) -> dict:
        if params.finalize_only:
            # Mode finalisation: aucun appel Apify
            finalized = await finalize_sheet(
                sheet_name=params.sheet_name, inputs_tab=params.inputs_tab
            )
            return {"finalize": finalized,
                    "message": "Results dédoublonné et Dashboard reconstruit depuis les résultats existants."}
        cleanup_summary: dict | None = None
        if params.cleanup_platforms:
            cleanup_summary = await cleanup_platform_rows(
                sheet_name=params.sheet_name, platforms=params.cleanup_platforms
            )
        if not params.platforms:
            # Mode préparation: crée les onglets results/dashboard, aucun appel Apify.
            prepared = await prepare_sheet(sheet_name=params.sheet_name)
            return {
                "prepared": True,
                "results_tab": prepared["results_tab"],
                "dashboard_tab": prepared["dashboard_tab"],
                "cleanup": cleanup_summary,
                "message": "Onglets results/dashboard prêts. Aucune recherche lancée.",
            }
        invalid = [p for p in params.platforms if p not in VALID_PLATFORMS]
        if invalid:
            raise ValueError(f"Plateformes non supportées: {invalid}. "
                             f"Valides: {sorted(VALID_PLATFORMS)}")
        if params.facebook_search_type not in FACEBOOK_SEARCH_TYPES:
            raise ValueError(f"facebook_search_type invalide: {params.facebook_search_type}. "
                             f"Valides: {sorted(FACEBOOK_SEARCH_TYPES)}")

        usage_start = await fetch_usage_usd()

        targets = await fetch_targets(
            sheet_name=params.sheet_name, inputs_tab=params.inputs_tab
        )
        if not targets:
            return {"processed": 0, "cleanup": cleanup_summary,
                    "message": "Aucune cible trouvée dans l'onglet Inputs"}

        # Onglets de sortie garantis présents avant le batch.
        await prepare_sheet(sheet_name=params.sheet_name)

        skipped_existing = 0
        missing_platforms: dict = {}
        if params.skip_existing:
            done_pairs = {tuple(x) for x in await fetch_done_pairs(sheet_name=params.sheet_name)}
            # une cible est "faite" pour une plateforme ssi ligne dashboard en succès
            missing_platforms = {
                t.target_id: [p for p in params.platforms if (t.target_id, p) not in done_pairs]
                for t in targets
            }
            before = len(targets)
            targets = [t for t in targets if missing_platforms[t.target_id]]
            skipped_existing = before - len(targets)
        else:
            missing_platforms = {t.target_id: list(params.platforms) for t in targets}
        if params.max_targets and params.max_targets > 0:
            if len(targets) > params.max_targets:
                targets = targets[:params.max_targets]
        if not targets:
            return {"processed": 0, "cleanup": cleanup_summary,
                    "skipped_existing": skipped_existing,
                    "message": "Toutes les cibles sont déjà traitées ou aucune restante."}

        # ------------------------------------------------------------------
        # Plateformes batchées: recherche par lot + attribution.
        # Chaque job = (clé precomputed, plateforme de recherche Apify, cibles).
        # - tiktok: lot natif clockworks pour toutes les cibles
        # - facebook: lot memo23 "pages" pour les cibles en mode "pages"
        #   (pages pour toutes, ou pages pour les organizations en mode "both")
        # ------------------------------------------------------------------
        size = max(1, params.batch_size)
        batch_jobs: list[tuple[str, str, list[TargetInput]]] = []
        for p in params.platforms:
            if p in BATCHED_PLATFORMS:
                batch_jobs.append((p, p, [t for t in targets if p in missing_platforms[t.target_id]]))
        if "facebook" in params.platforms:
            fb_pages_targets = [
                t for t in targets
                if "facebook" in missing_platforms[t.target_id]
                and _fb_mode(t.type, params.facebook_search_type) == "pages"
            ]
            if fb_pages_targets:
                batch_jobs.append(("facebook", "facebook_pages", fb_pages_targets))

        # rows par job, puis par nom de cible (search_query)
        precomputed: dict[str, dict[str, list[dict]]] = {key: {} for key, _, _ in batch_jobs}
        batch_stats: dict[str, dict] = {}
        for key, search_platform, needing in batch_jobs:
            if not needing:
                continue
            plat_batches = [needing[i:i + size] for i in range(0, len(needing), size)]
            items = [
                BatchSearchParams(platform=search_platform, keywords=[t.name for t in b])
                for b in plat_batches
            ]
            results = await workflows.execute_activities_in_parallel(
                activity=search_platform_batch,
                items=items,
                max_concurrent_scheduled_tasks=max(1, params.max_concurrent_batches),
            )
            stats = {"batches": len(plat_batches), "batch_failed": 0,
                     "unattributed": 0, "fallback_targets": 0}
            for b, res in zip(plat_batches, results):
                if res is None or res.get("failed"):
                    # lot échoué: ses cibles seront comptées en repli par la boucle finale
                    stats["batch_failed"] += 1
                    continue
                stats["unattributed"] += res.get("unattributed", 0)
                for row in res.get("rows", []):
                    # la plateforme du Results/Dashboard reste le nom utilisateur ("facebook")
                    row = dict(row, platform=key)
                    precomputed[key].setdefault(row["search_query"], []).append(row)
            # cibles sans aucune ligne attribuée (lot échoué inclus) -> repli individuel
            for t in needing:
                if t.name not in precomputed[key]:
                    stats["fallback_targets"] += 1
            batch_stats[key] = stats

        # ------------------------------------------------------------------
        # Plateformes: enfant par cible (lignes de lot transmises si dispo).
        # Les enfants n'écrivent PAS dans le Sheet: le parent écrit Results +
        # Dashboard en groupé, par vague de 50 enfants (~3 requêtes par vague
        # au lieu de ~20 par enfant, pour rester loin du quota Google Sheets).
        # ------------------------------------------------------------------
        batched_keys = [key for key, _, _ in batch_jobs if precomputed[key]]
        child_items = [
            ProcessTargetParams(
                target=t,
                sheet_name=params.sheet_name,
                # uniquement les plateformes manquantes/échouées de cette cible
                platforms=missing_platforms[t.target_id],
                facebook_search_mode=(
                    _fb_mode(t.type, params.facebook_search_type)
                    if "facebook" in missing_platforms[t.target_id] else ""
                ),
                precomputed_rows={
                    p: precomputed[p][t.name]
                    for p in batched_keys
                    if p in missing_platforms[t.target_id] and t.name in precomputed[p]
                } or None,
            )
            for t in targets
        ]
        wave_size = 50
        all_failures = 0
        total_relevant = 0
        results_rows_written = 0
        status_rows_written = 0
        for i in range(0, len(child_items), wave_size):
            chunk = child_items[i:i + wave_size]
            wave_results = await workflows.execute_activities_in_parallel(
                activity=run_target_child,
                items=chunk,
                max_concurrent_scheduled_tasks=max(1, params.max_concurrent_targets),
            )
            csv_rows: list[list] = []
            status_rows: list[list] = []
            # horodatage rempli par l'activité write_wave (datetime interdit dans le workflow)
            for child, res in zip(chunk, wave_results):
                if res is None:
                    all_failures += 1
                    continue
                total_relevant += res.get("total_relevant", 0)
                csv_rows.extend(res.get("result_rows", []))
                for st in res.get("platforms", []):
                    status_rows.append([
                        child.target.target_id, child.target.name,
                        st.get("platform", ""), st.get("searched", False),
                        st.get("accounts_returned", 0), st.get("accounts_checked", 0),
                        st.get("accounts_relevant", 0),
                        round(st.get("cost_usd", 0.0) or 0.0, 4),
                        st.get("error", ""), "",
                    ])
            if csv_rows or status_rows:
                w = await write_wave(
                    sheet_name=params.sheet_name,
                    csv_rows=csv_rows,
                    status_rows=status_rows,
                )
                results_rows_written += w.get("results_rows", 0)
                status_rows_written += w.get("status_rows", 0)

        usage_end = await fetch_usage_usd()
        processed = len(child_items) - all_failures
        return {
            "targets": len(targets),
            "processed": processed,
            "failed": all_failures,
            "accounts_relevant_total": total_relevant,
            "results_rows_written": results_rows_written,
            "status_rows_written": status_rows_written,
            "apify_usage_usd": round(usage_end - usage_start, 4),
            "facebook_search_type": params.facebook_search_type,
            "batch_stats": batch_stats,
            "cleanup": cleanup_summary,
            "skipped_existing": skipped_existing,
        }


@workflows.activity(
    start_to_close_timeout=timedelta(minutes=5),
    retry_policy_max_attempts=4,
)
async def write_wave(sheet_name: str, csv_rows: list[list], status_rows: list[list]) -> dict:
    """Écrit groupée d'une vague: append Results + upsert Dashboard en ~3 requêtes."""
    import httpx
    from .sheets import SheetsClient, find_spreadsheet_id

    now = datetime.utcnow().isoformat(timespec="seconds") + "Z"
    for row in status_rows:
        if len(row) < 10 or not row[9]:
            row += [""] * (10 - len(row))
            row[9] = now
    spreadsheet_id = await find_spreadsheet_id(sheet_name)
    sheets = SheetsClient(spreadsheet_id)
    async with httpx.AsyncClient(timeout=300) as client:
        n_results, n_status = await sheets.bulk_write(client, csv_rows, status_rows)
    return {"results_rows": n_results, "status_rows": n_status}


@workflows.activity(
    start_to_close_timeout=timedelta(hours=2),
    retry_policy_max_attempts=2,
)
async def run_target_child(params: ProcessTargetParams) -> dict:
    """Adaptateur (activité): exécute le workflow enfant pour une cible."""
    return await workflows.execute_workflow(
        ProcessTargetWorkflow, params=params
    )
