#
# Copyright (C) 2026 Nethesis S.r.l.
# SPDX-License-Identifier: GPL-3.0-or-later
#

"""Single sign-on for 2FAuth through an NS8 identity provider.

An IdP module (ns8-idp, ns8-keycloak, ns8-lemonldapng, ...) advertises an
"oidc" service. When the administrator selects one in the Settings page, this
module registers an OIDC client with it (the standard register-client action),
reads its discovery document and fills the OPENID_* variables 2FAuth expects.

The saved settings are non-secret environment entries (TWOFAUTH_SSO_*); the
client secret stays in state/passwords.env like the manual OpenID secret.

The manual OPENID_* fields keep working when no NS8 provider is selected.
"""

import json
import os
import re
import sys
import urllib.error
import urllib.request
from urllib.parse import urlsplit

import agent

CALLBACK = "/socialite/callback/openid"
IDP_MODULES = re.compile(r"(?:idp|keycloak|lemonldapng)[0-9]+")

OPENID_FIELDS = (
    "openid_authorize_url",
    "openid_token_url",
    "openid_userinfo_url",
    "openid_client_id",
)


def load():
    """The saved settings, written by store()."""
    return {
        "enabled": os.environ.get("TWOFAUTH_SSO_ENABLED") == "true",
        "provider": os.environ.get("TWOFAUTH_SSO_PROVIDER", ""),
        "domain": os.environ.get("TWOFAUTH_SSO_DOMAIN", ""),
        "issuer": os.environ.get("TWOFAUTH_SSO_ISSUER", ""),
        "client_id": os.environ.get("TWOFAUTH_SSO_CLIENT_ID", ""),
        "name": os.environ.get("TWOFAUTH_SSO_NAME", ""),
        "host": os.environ.get("TWOFAUTH_SSO_HOST", ""),
    }


def store(config):
    agent.mset_env({
        "TWOFAUTH_SSO_ENABLED": "true" if config.get("enabled") else "false",
        "TWOFAUTH_SSO_PROVIDER": config.get("provider", ""),
        "TWOFAUTH_SSO_DOMAIN": config.get("domain", ""),
        "TWOFAUTH_SSO_ISSUER": config.get("issuer", ""),
        "TWOFAUTH_SSO_CLIENT_ID": config.get("client_id", ""),
        "TWOFAUTH_SSO_NAME": config.get("name", ""),
        "TWOFAUTH_SSO_HOST": config.get("host", ""),
    })


def invalid(field, error):
    agent.set_status("validation-failed")
    json.dump([{"field": field, "parameter": field, "error": error}], sys.stdout)
    sys.exit(3)


def providers():
    """The NS8 identity providers that serve a user domain.

    They advertise themselves on the "oidc" service; read the record fields
    documented by the provider module before relying on them.
    """
    from agent.ldapproxy import Ldapproxy

    rdb = agent.redis_connect(use_replica=True)
    records = agent.list_service_providers(rdb, "oidc", "http", sortby="module_seq_asc")
    if not records:
        return []
    domains = sorted(Ldapproxy().get_domains_list())
    result = []
    for record in records:
        module = record.get("module_id", "")
        uuid = record.get("module_uuid")
        prefix = record.get("issuer_url_prefix", "")
        host = record.get("host", "")
        if not uuid or not IDP_MODULES.fullmatch(module):
            continue
        try:
            if (not host or urlsplit(prefix).netloc != host
                    or not prefix.startswith(f"https://{host}/") or not prefix.endswith("/")):
                continue
        except ValueError:
            continue
        served = [domain for domain in domains
                  if not record.get("domain") or domain == record["domain"]]
        if served:
            result.append({
                "id": uuid,
                "module": module,
                "label": record.get("ui_name") or module,
                "prefix": prefix,
                "domains": served,
            })
    return result


def public():
    """What the UI reads: never the client secret."""
    saved = load()
    return {
        "enabled": saved["enabled"],
        "provider": saved["provider"],
        "domain": saved["domain"],
        "issuer": saved["issuer"],
        "client_id": saved["client_id"],
        "name": saved["name"],
    }


def discovery(issuer):
    """The provider's OpenID discovery document."""
    url = issuer.rstrip("/") + "/.well-known/openid-configuration"
    request = urllib.request.Request(url, headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            document = json.load(response)
    except (urllib.error.URLError, OSError, ValueError):
        invalid("sso_provider", "sso_discovery_failed")
    for key in ("authorization_endpoint", "token_endpoint"):
        if not isinstance(document.get(key), str) or not document[key].startswith("https://"):
            invalid("sso_provider", "sso_discovery_failed")
    return document


def resolve(request, apply=False):
    """Validate the SSO choice, register the client (apply) and return the
    effective settings.

    The "openid" key is present only when the client was (re)registered: the
    caller then overwrites the OPENID_* fields with it. Otherwise the saved
    values are already in the environment.
    """
    previous = load()
    if "sso_provider" not in request:
        # Restore/clone call, or an older API client: keep the saved choice
        request = {"sso_provider": previous["provider"], "sso_domain": previous["domain"],
                   "sso_enabled": previous["enabled"]}
    provider = (request.get("sso_provider") or "").strip()
    domain = (request.get("sso_domain") or "").strip()
    if not provider:
        # No NS8 provider selected: the manual OpenID fields apply
        return {**previous, "enabled": False}

    host = os.environ.get("TRAEFIK_HOST", "")
    if os.environ.get("TRAEFIK_HTTP2HTTPS", "True") != "True":
        invalid("sso", "sso_https_required")
    endpoint = next((p for p in providers() if p["id"] == provider), None)
    if not endpoint:
        invalid("sso_provider", "sso_provider_unavailable")
    if domain not in endpoint["domains"]:
        invalid("sso_domain", "sso_domain_unavailable")

    issuer = endpoint["prefix"] + domain
    client_id = os.environ["MODULE_ID"]
    if (previous["enabled"] and previous["provider"] == provider
            and previous["domain"] == domain and previous["issuer"] == issuer
            and previous["client_id"] and previous["host"] == host):
        # Nothing changed: do not touch the IdP nor the saved secret
        return previous

    result = {
        "enabled": True,
        "provider": provider,
        "domain": domain,
        "issuer": issuer,
        "client_id": client_id,
        "host": host,
        "name": endpoint["label"][:100],
    }
    if not apply:
        return result

    rdb = agent.redis_connect()
    bound = agent.get_bound_domain_list(rdb)
    added = domain not in bound
    if added and not agent.bind_user_domains([*bound, domain]):
        invalid("sso_domain", "sso_registration_failed")
    try:
        response = agent.tasks.run(
            f"module/{endpoint['module']}", "register-client",
            data={
                "domain": domain,
                "redirect_uris": [f"https://{host}{CALLBACK}"],
                "post_logout_redirect_uris": [],
            },
            extra={"isNotificationHidden": True},
        )
    except Exception as ex:  # noqa: BLE001 - report, do not crash the save
        print(agent.SD_ERR + f"register-client failed: {ex}", file=sys.stderr)
        response = {}
    output = response.get("output") or {}
    secret = output.get("client_secret")
    if (response.get("exit_code") != 0
            or not output.get("client_id") or not isinstance(secret, str) or not secret):
        if added:
            agent.bind_user_domains(bound)
        invalid("sso_provider", "sso_registration_failed")

    document = discovery(issuer)
    result.update({
        "client_id": output["client_id"],
        "issuer": output.get("issuer") or issuer,
        "openid": {
            "openid_authorize_url": document["authorization_endpoint"],
            "openid_token_url": document["token_endpoint"],
            "openid_userinfo_url": document.get("userinfo_endpoint") or "",
            "openid_client_id": output["client_id"],
            "openid_client_secret": secret,
        },
    })
    return result
