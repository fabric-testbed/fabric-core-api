"""One-shot repair for people whose ``FabricPeople.org_affiliation`` FK is NULL
(issue #224).

``journey_tracker_utils``, ``people_uuid_get`` and ``core_api_metrics`` all
resolve affiliation *only* through that FK, so a NULL renders as ``null`` /
``'Unknown'``. The ordinary repair path is login-driven -- the worker
``person_refresh`` job backfills a NULL FK, but only for people who come back --
so dormant accounts never heal on their own. This walks the whole NULL
population once.

It never invents an organization name. Naming an org identity that COmanage has
no ``O`` attribute for is a product decision (issue #224, "possible fixes" 2),
so those people are counted and characterised, not written. Everything the
decision needs -- how many, which IdPs, and what attributes are actually
available on the nameless identities -- comes out in the report.

Read-only against COmanage (two GET shapes), and read-only against the database
unless ``--apply`` is passed.

Usage::

    # report only, no writes (default)
    python -m swagger_server.database.utils.repair_org_affiliation

    # rehearse on a slice, then commit the repair
    python -m swagger_server.database.utils.repair_org_affiliation --limit 25
    python -m swagger_server.database.utils.repair_org_affiliation --apply

    # machine-readable summary alongside the log
    python -m swagger_server.database.utils.repair_org_affiliation \
        --apply --json-out /var/log/fabric/org-affiliation-repair.json
"""

import argparse
import json
from collections import Counter

from swagger_server.api_logger import consoleLogger
from swagger_server.database.db import db
from swagger_server.database.models.people import FabricPeople, Organizations
from swagger_server.response_code import comanage_utils

# outcomes -- resolved
LINKED_EXISTING_ORG = "linked_existing_org"
CREATED_ORG = "created_org"
# outcomes -- unresolved, no write attempted
NO_ORG_IDENTITY_LINKS = "no_org_identity_links"
NO_ORGANIZATION_NAME = "no_organization_name"
ALL_ORG_IDENTITIES_DELETED = "all_org_identities_deleted"
NOT_ENROLLED = "not_enrolled"
ERROR = "error"

RESOLVED_OUTCOMES = (LINKED_EXISTING_ORG, CREATED_ORG)


def build_org_identity_catalog() -> dict:
    """Every OrgIdentity in the CO, keyed by Id -- one COmanage call.

    Prefetched so the per-person walk costs one call (the links) rather than
    two, and so a 600-person repair does not re-fetch the same identity dozens
    of times.
    """
    catalog = {}
    for identity in comanage_utils.api.org_identities_view_per_co().get(
        "OrgIdentities", []
    ):
        identity_id = identity.get("Id")
        if identity_id is not None:
            catalog[int(identity_id)] = identity
    consoleLogger.info(
        "repair_org_affiliation: org identity catalog = {0} entries".format(
            len(catalog)
        )
    )
    return catalog


def _org_identity(identity_id: int, catalog: dict) -> dict:
    """Catalog hit, else a targeted fetch (an identity outside the CO sweep)."""
    if identity_id in catalog:
        return catalog[identity_id]
    fetched = comanage_utils.org_identities_for_link(identity_id)
    return fetched[0] if fetched else {}


def linked_org_identities(fab_person, catalog: dict) -> tuple:
    """Live OrgIdentities linked to this person, plus the total link count.

    The count is returned separately so "no link at all" stays distinguishable
    from "every linked identity is deleted" -- different operational stories.

    Identities come back ordered by OrgIdentityId.

    Ordering is the point: the production loop
    (``comanage_utils.update_org_affiliation``) has no break and lets the LAST
    link win with no defined order, so which org becomes the FK is arbitrary
    for multi-affiliation people (issue #224's closing note, issue #76). The
    repair picks the lowest OrgIdentityId so a re-run is idempotent, and counts
    the multi-link population rather than papering over it.
    """
    identities = []
    links = comanage_utils.api.coorg_identity_links_view_by_identity(
        identity_type="copersonid", identity_id=fab_person.co_person_id
    ).get("CoOrgIdentityLinks", [])
    for link in links:
        identity_id = link.get("OrgIdentityId")
        if identity_id is None:
            continue
        identity = _org_identity(int(identity_id), catalog)
        if identity and not identity.get("Deleted"):
            identity.setdefault("Id", int(identity_id))
            identities.append(identity)
    return sorted(identities, key=lambda oi: int(oi.get("Id", 0))), len(links)


def repair_person(fab_person, catalog: dict, apply_changes: bool) -> tuple:
    """Resolve one person's org_affiliation FK. Returns (outcome, detail)."""
    if not fab_person.co_person_id:
        return NOT_ENROLLED, {}

    identities, link_count = linked_org_identities(fab_person, catalog)
    detail = {"links": link_count}
    if not link_count:
        return NO_ORG_IDENTITY_LINKS, detail
    if not identities:
        return ALL_ORG_IDENTITIES_DELETED, detail

    named = [oi for oi in identities if oi.get("O")]
    if not named:
        # The issue #224 case: the link exists and the identity is live, but
        # COmanage has no O attribute. Record what IS available so the naming
        # decision has numbers behind it.
        detail["available_affiliation"] = any(
            oi.get("Affiliation") for oi in identities
        )
        detail["org_identity_ids"] = [oi.get("Id") for oi in identities]
        return NO_ORGANIZATION_NAME, detail

    identity = named[0]
    identity_id = int(identity.get("Id"))
    detail["org_identity_id"] = identity_id
    detail["organization"] = identity.get("O")

    fab_org = Organizations.query.filter_by(org_identity_id=identity_id).one_or_none()
    outcome = LINKED_EXISTING_ORG
    if not fab_org:
        outcome = CREATED_ORG
        if not apply_changes:
            return outcome, detail
        fab_org = Organizations()
        fab_org.org_identity_id = identity_id
        fab_org.organization = identity.get("O")
        fab_org.affiliation = (
            identity.get("Affiliation") or comanage_utils.UNSPECIFIED_ORG_AFFILIATION
        )
        db.session.add(fab_org)
        db.session.commit()

    if apply_changes:
        fab_person.org_affiliation = fab_org.id
        db.session.commit()
    return outcome, detail


def _idp(fab_person) -> str:
    eppn = fab_person.eppn or ""
    return eppn.split("@")[-1] if "@" in eppn else "(no eppn)"


def repair_null_org_affiliations(
    apply_changes: bool = False, limit: int = None
) -> dict:
    """Walk every person with a NULL org_affiliation FK and report the outcome."""
    query = FabricPeople.query.filter(FabricPeople.org_affiliation.is_(None)).order_by(
        FabricPeople.id
    )
    if limit:
        query = query.limit(limit)
    people = query.all()

    total_people = FabricPeople.query.count()
    consoleLogger.info(
        "repair_org_affiliation: {0} of {1} people have a NULL org_affiliation ({2})".format(
            len(people), total_people, "APPLY" if apply_changes else "DRY RUN"
        )
    )

    catalog = build_org_identity_catalog()
    outcomes = Counter()
    unresolved_by_idp = Counter()
    nameless_with_affiliation = 0
    multi_link_people = 0
    unresolved_with_user_org_affiliations = 0

    for fab_person in people:
        try:
            outcome, detail = repair_person(fab_person, catalog, apply_changes)
        except Exception as exc:  # one bad person must not end the walk
            db.session.rollback()
            consoleLogger.error(
                "repair_org_affiliation: usr:{0}: {1}: {2}".format(
                    fab_person.uuid, type(exc).__name__, exc
                )
            )
            outcomes[ERROR] += 1
            continue

        outcomes[outcome] += 1
        if detail.get("links", 0) > 1:
            multi_link_people += 1
        if outcome not in RESOLVED_OUTCOMES:
            unresolved_by_idp[_idp(fab_person)] += 1
            # issue #224 check 1: is the affiliation already recorded in the
            # string list that no consumer reads?
            if fab_person.user_org_affiliations:
                unresolved_with_user_org_affiliations += 1
        if outcome == NO_ORGANIZATION_NAME and detail.get("available_affiliation"):
            nameless_with_affiliation += 1

    resolved = sum(outcomes[o] for o in RESOLVED_OUTCOMES)
    report = {
        "applied": apply_changes,
        "people_total": total_people,
        "people_scanned": len(people),
        "resolved": resolved,
        "unresolved": len(people) - resolved,
        "outcomes": dict(outcomes),
        "multi_link_people": multi_link_people,
        "unresolved_with_user_org_affiliations": unresolved_with_user_org_affiliations,
        "unresolved_by_idp": dict(unresolved_by_idp.most_common(20)),
        "nameless_org_identities_with_affiliation_value": nameless_with_affiliation,
    }
    _log_report(report)
    return report


def _log_report(report: dict) -> None:
    consoleLogger.info(
        "repair_org_affiliation: scanned={0} resolved={1} unresolved={2} ({3})".format(
            report["people_scanned"],
            report["resolved"],
            report["unresolved"],
            "APPLIED" if report["applied"] else "DRY RUN - nothing written",
        )
    )
    for outcome, count in sorted(report["outcomes"].items()):
        consoleLogger.info("repair_org_affiliation:   {0} = {1}".format(outcome, count))
    if report["unresolved_by_idp"]:
        consoleLogger.info("repair_org_affiliation: unresolved by IdP (top 20):")
        for idp, count in report["unresolved_by_idp"].items():
            consoleLogger.info("repair_org_affiliation:   {0} = {1}".format(idp, count))
    consoleLogger.info(
        "repair_org_affiliation: unresolved people that already carry a "
        "user_org_affiliations row = {0}".format(
            report["unresolved_with_user_org_affiliations"]
        )
    )
    consoleLogger.info(
        "repair_org_affiliation: nameless org identities that do carry an "
        "Affiliation value = {0}".format(
            report["nameless_org_identities_with_affiliation_value"]
        )
    )
    if report["multi_link_people"]:
        consoleLogger.warning(
            "repair_org_affiliation: {0} people have more than one org identity "
            "link - the production loop lets the last one win (issue #76); this "
            "repair took the lowest OrgIdentityId".format(report["multi_link_people"])
        )


def _parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Repair NULL FabricPeople.org_affiliation FKs from COmanage (issue #224)"
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="commit the repair; without it the script reports and writes nothing",
    )
    parser.add_argument(
        "--limit", type=int, default=None, help="only walk the first N affected people"
    )
    parser.add_argument(
        "--json-out", default=None, help="also write the summary to this path as JSON"
    )
    return parser.parse_args(argv)


def main(argv=None) -> dict:
    args = _parse_args(argv)
    report = repair_null_org_affiliations(apply_changes=args.apply, limit=args.limit)
    if args.json_out:
        with open(args.json_out, "w") as outfile:
            json.dump(report, outfile, indent=2)
        consoleLogger.info("repair_org_affiliation: wrote {0}".format(args.json_out))
    if not args.apply:
        consoleLogger.info(
            "repair_org_affiliation: DRY RUN - re-run with --apply to commit"
        )
    return report


if __name__ == "__main__":
    from swagger_server.__main__ import app

    app.app_context().push()
    main()
