"""Intégration dans un Home Assistant de test, carte simulée par aioclient_mock.

    .venv/Scripts/python -m pytest
"""
import asyncio
import json
from pathlib import Path
from unittest.mock import patch

import aiohttp
import pytest
from homeassistant.config_entries import SOURCE_USER, ConfigEntryState
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_USERNAME, STATE_OFF, STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.loader import async_get_custom_components
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.components.diagnostics import (
    get_diagnostics_for_config_entry,
)
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMockResponse

from custom_components.solisart.const import (
    CONF_ECRITURE_VERSION_NON_TESTEE,
    CONF_INTERVALLE_ETAT,
    CONF_INTERVALLE_REGLAGES,
    DOMAIN,
    URL_TICKETS,
)
from tests.carte_simulee import appliquer

FIXTURES = Path(__file__).parents[1] / "fixtures"
HOTE = "192.0.2.10"
STATUS = f"http://{HOTE}/XML/status.xml"
HORLOGE = f"http://{HOTE}/XML/dtstat.xml"
PARAM = f"http://{HOTE}/param.htm"
DONNEES = {CONF_HOST: HOTE, CONF_USERNAME: "essai", CONF_PASSWORD: "mot-de-passe-essai"}


def carte(aioclient_mock, status=200, param=200, param_corps=None, exc=None, horloge=200, horloge_corps=None):
    """Simule la carte : pages réelles anonymisées, ou erreurs demandées."""
    aioclient_mock.clear_requests()
    aioclient_mock.get(STATUS, status=status, content=(FIXTURES / "status_reel.xml").read_bytes(), exc=exc)
    aioclient_mock.get(HORLOGE, status=horloge, exc=exc,
                       content=horloge_corps or (FIXTURES / "dtstat_reel.xml").read_bytes())
    aioclient_mock.get(PARAM, status=param, content=param_corps or (FIXTURES / "param_reel.htm").read_bytes())


VERSIONS_REELLES = b"XXXX - SRB_32MX_vD.50-5 - WEB_vA.98"


def page_version(versions):
    """Page réelle dont la ligne des versions est remplacée par `versions` (octets)."""
    page = (FIXTURES / "param_reel.htm").read_bytes()
    assert page.count(VERSIONS_REELLES) == 1
    return page.replace(VERSIONS_REELLES, versions)


def carte_reglable(aioclient_mock, sourde=False, versions=VERSIONS_REELLES):
    """Simule une carte qui enregistre les POST de param.htm (sauf si `sourde`) et
    répond 302. `versions` remplace la ligne des versions de la page. Rend la liste
    des corps reçus."""
    page = [page_version(versions)]
    recus = []

    async def lire(method, url, data):
        return AiohttpClientMockResponse(method, url, response=page[0])

    async def enregistrer(method, url, data):
        recus.append(data)
        if not sourde:
            page[0] = appliquer(page[0], data)
        return AiohttpClientMockResponse(method, url, status=302)

    aioclient_mock.clear_requests()
    aioclient_mock.get(STATUS, content=(FIXTURES / "status_reel.xml").read_bytes())
    aioclient_mock.get(HORLOGE, content=(FIXTURES / "dtstat_reel.xml").read_bytes())
    aioclient_mock.get(PARAM, side_effect=lire)
    aioclient_mock.post(PARAM, side_effect=enregistrer)
    return recus


async def installer(hass, aioclient_mock, reglable=False, options=None, **carte_kw):
    """Ajoute une entrée déjà configurée et la démarre."""
    if not reglable:
        carte(aioclient_mock, **carte_kw)
    entree = MockConfigEntry(domain=DOMAIN, data=DONNEES, minor_version=2, options=options or {})
    entree.add_to_hass(hass)
    await hass.config_entries.async_setup(entree.entry_id)
    await hass.async_block_till_done()
    if entree.state is ConfigEntryState.LOADED:
        entree.runtime_data.delai_regroupement = 0.01
    return entree


def entite(hass, entree, balise):
    """entity_id de la balise ou du champ, retrouvé par son identifiant unique."""
    registre = er.async_get(hass)
    for domaine in ("sensor", "binary_sensor", "select", "number", "text", "climate", "water_heater"):
        trouve = registre.async_get_entity_id(domaine, DOMAIN, f"{entree.entry_id}_{balise}")
        if trouve:
            return trouve
    return None


async def test_ajout_reussi(hass: HomeAssistant, aioclient_mock):
    carte(aioclient_mock)
    resultat = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert resultat["type"] is FlowResultType.FORM
    resultat = await hass.config_entries.flow.async_configure(resultat["flow_id"], DONNEES)
    assert resultat["type"] is FlowResultType.CREATE_ENTRY
    assert resultat["data"] == DONNEES
    assert resultat["result"].unique_id is None


async def _erreur_du_formulaire(hass, aioclient_mock, **carte_kw):
    carte(aioclient_mock, **carte_kw)
    resultat = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    resultat = await hass.config_entries.flow.async_configure(resultat["flow_id"], DONNEES)
    assert resultat["type"] is FlowResultType.FORM
    return resultat["errors"]["base"]


async def test_ajout_carte_injoignable(hass, aioclient_mock, caplog):
    assert await _erreur_du_formulaire(hass, aioclient_mock, exc=aiohttp.ClientError("câble débranché")) == "cannot_connect"
    assert "/XML/status.xml : ClientError câble débranché" in caplog.text


@pytest.mark.parametrize(("pages", "detail"), [
    ({"status": 404}, "/XML/status.xml : HTTP 404"),
    ({"param": 500}, "/param.htm : HTTP 500"),
])
async def test_ajout_page_en_erreur(hass, aioclient_mock, caplog, pages, detail):
    assert await _erreur_du_formulaire(hass, aioclient_mock, **pages) == "http_error"
    assert detail in caplog.text


async def test_ajout_identifiant_refuse(hass, aioclient_mock):
    assert await _erreur_du_formulaire(hass, aioclient_mock, param=401) == "invalid_auth"


async def test_ajout_autre_appareil(hass, aioclient_mock, caplog):
    corps = b"<html><body>Autre appareil</body></html>"
    assert await _erreur_du_formulaire(hass, aioclient_mock, param_corps=corps) == "not_solisart"
    assert "absent de param.htm" in caplog.text


async def test_ajout_en_double(hass, aioclient_mock):
    await installer(hass, aioclient_mock)
    resultat = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    resultat = await hass.config_entries.flow.async_configure(
        resultat["flow_id"], {**DONNEES, CONF_HOST: f"http://{HOTE}/"})
    assert resultat["type"] is FlowResultType.ABORT
    assert resultat["reason"] == "already_configured"


async def test_entites(hass, aioclient_mock):
    entree = await installer(hass, aioclient_mock)
    assert entree.state is ConfigEntryState.LOADED
    etat = lambda balise: hass.states.get(entite(hass, entree, balise))  # noqa: E731
    assert etat("t1").state == "53.4"
    assert etat("t1").attributes["unit_of_measurement"] == "°C"
    assert etat("triac6").state == "100.0"
    assert etat("v3vsol").state == "0.0"
    assert etat("fl5").state == "0.0"
    assert etat("mrel1").state == STATE_OFF
    nombre = len(er.async_entries_for_config_entry(er.async_get(hass), entree.entry_id))
    assert nombre == 45 + 3 + 6 + 3 * 7 + 2 + 1 + 3, nombre


async def test_sonde_absente_desactivee(hass, aioclient_mock):
    entree = await installer(hass, aioclient_mock)
    registre = er.async_get(hass)
    assert registre.async_get(entite(hass, entree, "t5")).disabled_by is er.RegistryEntryDisabler.INTEGRATION
    assert registre.async_get(entite(hass, entree, "t1")).disabled_by is None


async def test_noms_traduits(hass, aioclient_mock):
    entree = await installer(hass, aioclient_mock)
    nom = lambda balise: hass.states.get(entite(hass, entree, balise)).name  # noqa: E731
    assert nom("t1") == "SolisArt Probe T1"
    assert nom("triac2") == "SolisArt Circulator TRIAC2"
    assert nom("v3vapp") == "SolisArt Valve V3VAPP"
    assert nom("fl1") == "SolisArt Flow FL1"
    assert nom("mrel1") == "SolisArt Relay MREL1"


async def test_carte_perdue_puis_retrouvee(hass, aioclient_mock):
    entree = await installer(hass, aioclient_mock)
    coordinateur = entree.runtime_data
    carte(aioclient_mock, exc=aiohttp.ClientError())
    await coordinateur.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(entite(hass, entree, "t1")).state == STATE_UNAVAILABLE
    assert coordinateur.last_exception.translation_key == "lecture_etat_impossible"
    carte(aioclient_mock)
    await coordinateur.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(entite(hass, entree, "t1")).state == "53.4"


async def test_param_lu_au_rythme_lent(hass, aioclient_mock):
    entree = await installer(hass, aioclient_mock)
    await entree.runtime_data.async_refresh()
    appels = [str(appel[1]) for appel in aioclient_mock.mock_calls]
    assert appels.count(STATUS) == 2 and appels.count(PARAM) == 1, appels


async def test_identifiant_refuse_demande_reauthentification(hass, aioclient_mock):
    entree = await installer(hass, aioclient_mock, param=401)
    assert entree.state is ConfigEntryState.SETUP_ERROR
    flux = hass.config_entries.flow.async_progress()
    assert [f["context"]["source"] for f in flux] == ["reauth"]
    carte(aioclient_mock)
    resultat = await hass.config_entries.flow.async_configure(
        flux[0]["flow_id"], {CONF_USERNAME: "essai", CONF_PASSWORD: "nouveau"})
    assert resultat["type"] is FlowResultType.ABORT
    assert resultat["reason"] == "reauth_successful"
    assert entree.data[CONF_PASSWORD] == "nouveau"
    await hass.async_block_till_done()
    assert entree.state is ConfigEntryState.LOADED


async def test_options(hass, aioclient_mock):
    entree = await installer(hass, aioclient_mock)
    resultat = await hass.config_entries.options.async_init(entree.entry_id)
    resultat = await hass.config_entries.options.async_configure(
        resultat["flow_id"], {CONF_INTERVALLE_ETAT: 60, CONF_INTERVALLE_REGLAGES: 600})
    assert resultat["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert entree.runtime_data.update_interval.total_seconds() == 60


async def test_diagnostic_sans_identifiant(hass, aioclient_mock, hass_client):
    entree = await installer(hass, aioclient_mock)
    diag = await get_diagnostics_for_config_entry(hass, hass_client, entree)
    texte = str(diag)
    assert DONNEES[CONF_PASSWORD] not in texte and HOTE not in texte
    assert diag["balises_inconnues"] == {"flpws": "1", "getSave": "142"}
    assert [z["index"] for z in diag["reglages"]["zones"]] == [0, 1, 6]


async def test_entites_de_reglage(hass, aioclient_mock):
    entree = await installer(hass, aioclient_mock)
    etat = lambda champ: hass.states.get(entite(hass, entree, champ))  # noqa: E731
    assert etat("U06_0").state == "soleil_appoint"
    assert etat("U06_0").name == "SolisArt Heating mode RDC"
    assert etat("U06_6").name == "SolisArt Hot water heating mode"
    assert etat("U06_0").attributes["options"] == ["arret", "soleil", "soleil_appoint"]
    assert etat("U09_1").name == "SolisArt Comfort temperature Etage"
    assert etat("U09_1").state == "18.5"
    assert etat("U10_1").state == "18.0"
    assert (etat("U09_0").attributes["min"], etat("U09_0").attributes["max"]) == (10, 40)
    assert (etat("U10_6").attributes["min"], etat("U10_6").attributes["max"]) == (20, 80)
    assert etat("U09_6").attributes["step"] == 0.1
    assert entite(hass, entree, "U06_2") is None


def _postes(aioclient_mock):
    return [appel for appel in aioclient_mock.mock_calls if appel[0].lower() == "post"]


async def test_mode_ecrit_puis_confirme(hass, aioclient_mock):
    recus = carte_reglable(aioclient_mock)
    entree = await installer(hass, aioclient_mock, reglable=True)
    await hass.services.async_call("select", "select_option",
                                   {"entity_id": entite(hass, entree, "U06_0"), "option": "soleil"},
                                   blocking=True)
    assert len(recus) == 1 and b"U06_0=1&" in recus[0] and b"U06_1=2&" in recus[0]
    entetes = _postes(aioclient_mock)[0][3]
    assert entetes["Referer"] == PARAM
    assert entetes["Content-Type"] == "application/x-www-form-urlencoded"
    assert hass.states.get(entite(hass, entree, "U06_0")).state == "soleil"


async def test_consigne_ecrite(hass, aioclient_mock):
    recus = carte_reglable(aioclient_mock)
    entree = await installer(hass, aioclient_mock, reglable=True)
    await hass.services.async_call("number", "set_value",
                                   {"entity_id": entite(hass, entree, "U09_6"), "value": 55},
                                   blocking=True)
    assert b"U09_6=55.0&" in recus[0]
    assert hass.states.get(entite(hass, entree, "U09_6")).state == "55.0"


async def test_zone_arretee_consignes_indisponibles(hass, aioclient_mock):
    carte_reglable(aioclient_mock)
    entree = await installer(hass, aioclient_mock, reglable=True)
    await hass.services.async_call("select", "select_option",
                                   {"entity_id": entite(hass, entree, "U06_1"), "option": "arret"},
                                   blocking=True)
    assert hass.states.get(entite(hass, entree, "U09_1")).state == STATE_UNAVAILABLE
    assert hass.states.get(entite(hass, entree, "U10_1")).state == STATE_UNAVAILABLE
    assert hass.states.get(entite(hass, entree, "U09_0")).state == "18.5"


async def test_carte_qui_n_applique_rien(hass, aioclient_mock):
    recus = carte_reglable(aioclient_mock, sourde=True)
    entree = await installer(hass, aioclient_mock, reglable=True)
    with pytest.raises(HomeAssistantError) as err:
        await hass.services.async_call("select", "select_option",
                                       {"entity_id": entite(hass, entree, "U06_6"), "option": "arret"},
                                       blocking=True)
    assert err.value.translation_key == "ecriture_non_confirmee"
    assert err.value.translation_placeholders == {"detail": "U06_6 0 → 2"}
    assert str(err.value) == "The controller did not keep the values sent (requested → read back): U06_6 0 → 2"
    await hass.async_block_till_done()
    assert len(recus) == 1
    assert hass.states.get(entite(hass, entree, "U06_6")).state == "soleil_appoint"


async def test_demandes_rapprochees_regroupees(hass, aioclient_mock):
    recus = carte_reglable(aioclient_mock)
    entree = await installer(hass, aioclient_mock, reglable=True)
    entree.runtime_data.delai_regroupement = 0.2
    regler = lambda champ, valeur: hass.services.async_call(  # noqa: E731
        "number", "set_value", {"entity_id": entite(hass, entree, champ), "value": valeur}, blocking=True)
    await asyncio.gather(regler("U09_6", 52), regler("U09_6", 53), regler("U10_6", 40))
    assert len(recus) == 1
    assert b"U09_6=53.0&" in recus[0] and b"U10_6=40.0&" in recus[0]
    assert hass.states.get(entite(hass, entree, "U09_6")).state == "53.0"


async def test_lot_annule_au_dechargement(hass, aioclient_mock):
    recus = carte_reglable(aioclient_mock)
    entree = await installer(hass, aioclient_mock, reglable=True)
    entree.runtime_data.delai_regroupement = 30
    appel = hass.async_create_task(hass.services.async_call(
        "number", "set_value", {"entity_id": entite(hass, entree, "U09_6"), "value": 52}, blocking=True))
    await asyncio.sleep(0)
    await hass.config_entries.async_unload(entree.entry_id)
    with pytest.raises(HomeAssistantError) as err:
        await asyncio.wait_for(appel, 5)
    assert err.value.translation_key == "ecriture_annulee"
    assert recus == []


async def test_logo_fourni(hass):
    integration = (await async_get_custom_components(hass))[DOMAIN]
    assert integration.has_branding
    dossier = Path(integration.file_path) / "brand"
    for nom in ("icon.png", "icon@2x.png", "logo.png", "logo@2x.png", "dark_logo.png", "dark_logo@2x.png"):
        assert (dossier / nom).read_bytes()[:8] == b"\x89PNG\r\n\x1a\n", nom


async def test_plannings(hass, aioclient_mock):
    entree = await installer(hass, aioclient_mock)
    etat = hass.states.get(entite(hass, entree, "planning_1_0"))
    assert etat.name == "SolisArt Schedule Etage Monday"
    assert etat.state == "00:00-01:00, 21:00-24:00"
    assert hass.states.get(entite(hass, entree, "planning_6_6")).name == "SolisArt Hot water schedule Sunday"
    assert er.async_get(hass).async_get(etat.entity_id).entity_category is er.EntityCategory.CONFIG
    assert entite(hass, entree, "planning_2_0") is None


async def test_planning_ecrit(hass, aioclient_mock):
    recus = carte_reglable(aioclient_mock)
    entree = await installer(hass, aioclient_mock, reglable=True)
    cible = entite(hass, entree, "planning_1_2")
    await hass.services.async_call("text", "set_value", {"entity_id": cible, "value": "6-8:30, 21h-24h"},
                                   blocking=True)
    assert len(recus) == 1 and b"P120=0&P121=240&P122=1&" in recus[0]
    assert hass.states.get(cible).state == "06:00-08:30, 21:00-24:00"


async def test_planning_illisible_refuse(hass, aioclient_mock):
    recus = carte_reglable(aioclient_mock)
    entree = await installer(hass, aioclient_mock, reglable=True)
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call("text", "set_value",
                                       {"entity_id": entite(hass, entree, "planning_1_2"), "value": "7h15-9h"},
                                       blocking=True)
    assert err.value.translation_key == "refus_plage_demi_heure"
    assert str(err.value) == 'Range "7h15-9h": times go by half hours, from 00:00 to 24:00'
    assert recus == []


async def test_copier_planning(hass, aioclient_mock):
    recus = carte_reglable(aioclient_mock)
    entree = await installer(hass, aioclient_mock, reglable=True)
    cibles = [entite(hass, entree, n) for n in ("planning_1_5", "planning_1_6", "planning_0_6")]
    await hass.services.async_call(DOMAIN, "copy_schedule",
                                   {"source": entite(hass, entree, "planning_6_0"), "targets": cibles},
                                   blocking=True)
    assert len(recus) == 1
    attendu = hass.states.get(entite(hass, entree, "planning_6_0")).state
    assert [hass.states.get(c).state for c in cibles] == [attendu] * 3
    assert hass.states.get(entite(hass, entree, "planning_1_4")).state == "00:00-01:00, 21:00-24:00"


async def test_copier_planning_vers_autre_entite(hass, aioclient_mock):
    recus = carte_reglable(aioclient_mock)
    entree = await installer(hass, aioclient_mock, reglable=True)
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(DOMAIN, "copy_schedule",
                                       {"source": entite(hass, entree, "planning_1_0"),
                                        "targets": [entite(hass, entree, "U09_0")]},
                                       blocking=True)
    assert recus == []


VERSION_INCONNUE = b"XXXX - SRB_32MX_vD.51-0 - WEB_vA.99"


def probleme_version(hass, entree):
    """Problème « version non testée » de l'entrée dans Réparations, ou None."""
    return ir.async_get(hass).async_get_issue(DOMAIN, f"version_non_testee_{entree.entry_id}")


async def _toutes_les_ecritures(hass, entree):
    """Tente chaque sorte d'écriture et rend les erreurs levées."""
    appels = [
        ("select", "select_option", {"entity_id": entite(hass, entree, "U06_0"), "option": "soleil"}),
        ("number", "set_value", {"entity_id": entite(hass, entree, "U09_6"), "value": 55}),
        ("text", "set_value", {"entity_id": entite(hass, entree, "planning_1_2"), "value": "06:00-08:00"}),
        (DOMAIN, "copy_schedule", {"source": entite(hass, entree, "planning_6_0"),
                                     "targets": [entite(hass, entree, "planning_6_1")]}),
    ]
    erreurs = []
    for domaine, service, donnees in appels:
        with pytest.raises(HomeAssistantError) as err:
            await hass.services.async_call(domaine, service, donnees, blocking=True)
        erreurs.append(err.value)
    return erreurs


async def test_version_testee_sans_probleme(hass, aioclient_mock):
    carte_reglable(aioclient_mock)
    entree = await installer(hass, aioclient_mock, reglable=True)
    assert probleme_version(hass, entree) is None


async def test_version_non_testee_ecriture_refusee(hass, aioclient_mock):
    recus = carte_reglable(aioclient_mock, versions=VERSION_INCONNUE)
    entree = await installer(hass, aioclient_mock, reglable=True)
    assert hass.states.get(entite(hass, entree, "t1")).state == "53.4"
    erreurs = await _toutes_les_ecritures(hass, entree)
    assert [e.translation_key for e in erreurs] == ["version_non_testee"] * 4
    assert erreurs[0].translation_placeholders["version_web"] == "WEB_vA.99"
    assert recus == [] and _postes(aioclient_mock) == []
    probleme = probleme_version(hass, entree)
    assert probleme is not None and probleme.translation_key == "version_non_testee"
    assert probleme.translation_placeholders["version_carte"] == "SRB_32MX_vD.51-0"
    assert probleme.translation_placeholders["versions_testees"] == "SRB_32MX_vD.50-5 / WEB_vA.98"
    assert probleme.learn_more_url == URL_TICKETS


async def test_version_illisible_ecriture_refusee(hass, aioclient_mock):
    recus = carte_reglable(aioclient_mock, versions=b"XXXX")
    entree = await installer(hass, aioclient_mock, reglable=True)
    erreurs = await _toutes_les_ecritures(hass, entree)
    assert erreurs[0].translation_placeholders["version_carte"] == "?"
    assert recus == []
    assert probleme_version(hass, entree).translation_placeholders["version_web"] == "?"


async def test_option_autorise_ecriture(hass, aioclient_mock):
    recus = carte_reglable(aioclient_mock, versions=VERSION_INCONNUE)
    entree = await installer(hass, aioclient_mock, reglable=True,
                             options={CONF_ECRITURE_VERSION_NON_TESTEE: True})
    await hass.services.async_call("number", "set_value",
                                   {"entity_id": entite(hass, entree, "U09_6"), "value": 55},
                                   blocking=True)
    assert len(recus) == 1
    assert probleme_version(hass, entree) is None


async def test_probleme_retire_quand_la_version_devient_testee(hass, aioclient_mock):
    carte_reglable(aioclient_mock, versions=VERSION_INCONNUE)
    entree = await installer(hass, aioclient_mock, reglable=True)
    assert probleme_version(hass, entree) is not None
    carte_reglable(aioclient_mock)
    entree.runtime_data.relire_reglages()
    await entree.runtime_data.async_refresh()
    assert probleme_version(hass, entree) is None


async def test_version_changee_juste_avant_l_ecriture(hass, aioclient_mock):
    carte_reglable(aioclient_mock)
    entree = await installer(hass, aioclient_mock, reglable=True)
    recus = carte_reglable(aioclient_mock, versions=VERSION_INCONNUE)
    for domaine, champ, valeur in (("number", "U09_6", 55), ("text", "planning_1_2", "06:00-08:00")):
        with pytest.raises(HomeAssistantError) as err:
            await hass.services.async_call(domaine, "set_value",
                                           {"entity_id": entite(hass, entree, champ), "value": valeur},
                                           blocking=True)
        assert err.value.translation_key == "version_non_testee", domaine
    assert recus == []


async def test_probleme_retire_avec_l_entree(hass, aioclient_mock):
    carte_reglable(aioclient_mock, versions=VERSION_INCONNUE)
    entree = await installer(hass, aioclient_mock, reglable=True)
    assert probleme_version(hass, entree) is not None
    await hass.config_entries.async_remove(entree.entry_id)
    await hass.async_block_till_done()
    assert probleme_version(hass, entree) is None


async def test_option_proposee_desactivee(hass, aioclient_mock):
    entree = await installer(hass, aioclient_mock)
    resultat = await hass.config_entries.options.async_init(entree.entry_id)
    schema = resultat["data_schema"].schema
    cle = next(c for c in schema if c == CONF_ECRITURE_VERSION_NON_TESTEE)
    assert cle.default() is False


def test_url_des_tickets_comme_le_manifeste():
    manifeste = json.loads((Path(__file__).parents[2] / "custom_components" / "solisart" / "manifest.json").read_text())
    assert URL_TICKETS == manifeste["issue_tracker"]


NOUVEL_HOTE = "192.0.2.11"


def autre_adresse(aioclient_mock, param=200, exc=None):
    """Ajoute la même carte simulée à NOUVEL_HOTE, sans retirer l'ancienne adresse."""
    aioclient_mock.get(f"http://{NOUVEL_HOTE}/XML/status.xml", exc=exc,
                       content=(FIXTURES / "status_reel.xml").read_bytes())
    aioclient_mock.get(f"http://{NOUVEL_HOTE}/XML/dtstat.xml",
                       content=(FIXTURES / "dtstat_reel.xml").read_bytes())
    aioclient_mock.get(f"http://{NOUVEL_HOTE}/param.htm", status=param,
                       content=(FIXTURES / "param_reel.htm").read_bytes())


async def _reconfigurer(hass, entree, donnees):
    resultat = await entree.start_reconfigure_flow(hass)
    assert resultat["type"] is FlowResultType.FORM and resultat["step_id"] == "reconfigure"
    return await hass.config_entries.flow.async_configure(resultat["flow_id"], donnees)


async def test_reconfigurer_l_adresse_garde_les_entites(hass, aioclient_mock):
    entree = await installer(hass, aioclient_mock)
    registre = er.async_get(hass)
    avant = {e.entity_id: e.unique_id for e in er.async_entries_for_config_entry(registre, entree.entry_id)}
    autre_adresse(aioclient_mock)
    resultat = await _reconfigurer(hass, entree, {CONF_HOST: NOUVEL_HOTE, CONF_USERNAME: "essai"})
    await hass.async_block_till_done()
    assert resultat["type"] is FlowResultType.ABORT and resultat["reason"] == "reconfigure_successful"
    assert entree.data == {**DONNEES, CONF_HOST: NOUVEL_HOTE}
    assert entree.unique_id is None
    assert entree.title == f"SolisArt ({NOUVEL_HOTE})"
    apres = {e.entity_id: e.unique_id for e in er.async_entries_for_config_entry(registre, entree.entry_id)}
    assert apres == avant
    assert entree.state is ConfigEntryState.LOADED
    assert hass.states.get(entite(hass, entree, "t1")).state == "53.4"
    appels = [str(appel[1]) for appel in aioclient_mock.mock_calls]
    assert f"http://{NOUVEL_HOTE}/XML/status.xml" in appels


async def test_reconfigurer_recharge_une_seule_fois(hass, aioclient_mock, caplog):
    """Un écouteur de modification en plus du rechargement du formulaire relirait la carte
    deux fois, et Home Assistant le signale au journal."""
    entree = await installer(hass, aioclient_mock)
    autre_adresse(aioclient_mock)
    with patch.object(hass.config_entries, "async_reload", wraps=hass.config_entries.async_reload) as recharge:
        await _reconfigurer(hass, entree, {CONF_HOST: NOUVEL_HOTE, CONF_USERNAME: "essai"})
        await hass.async_block_till_done()
    assert recharge.call_count == 1
    assert entree.state is ConfigEntryState.LOADED
    assert "update listener" not in caplog.text


async def test_reconfigurer_avec_nouveau_mot_de_passe(hass, aioclient_mock):
    entree = await installer(hass, aioclient_mock)
    autre_adresse(aioclient_mock)
    await _reconfigurer(hass, entree, {CONF_HOST: HOTE, CONF_USERNAME: "zone", CONF_PASSWORD: "nouveau"})
    assert entree.data == {CONF_HOST: HOTE, CONF_USERNAME: "zone", CONF_PASSWORD: "nouveau"}
    await hass.async_block_till_done()
    assert entree.state is ConfigEntryState.LOADED


async def test_reconfigurer_vers_une_carte_muette(hass, aioclient_mock):
    entree = await installer(hass, aioclient_mock)
    autre_adresse(aioclient_mock, exc=aiohttp.ClientError())
    resultat = await _reconfigurer(hass, entree, {CONF_HOST: NOUVEL_HOTE, CONF_USERNAME: "essai"})
    assert resultat["type"] is FlowResultType.FORM and resultat["errors"] == {"base": "cannot_connect"}
    assert entree.data[CONF_HOST] == HOTE


async def test_reconfigurer_identifiant_refuse(hass, aioclient_mock):
    entree = await installer(hass, aioclient_mock)
    autre_adresse(aioclient_mock, param=401)
    resultat = await _reconfigurer(hass, entree, {CONF_HOST: NOUVEL_HOTE, CONF_USERNAME: "essai"})
    assert resultat["errors"] == {"base": "invalid_auth"}


async def test_reconfigurer_vers_l_adresse_d_une_autre_carte(hass, aioclient_mock):
    entree = await installer(hass, aioclient_mock)
    MockConfigEntry(domain=DOMAIN, data={**DONNEES, CONF_HOST: NOUVEL_HOTE},
                    minor_version=2).add_to_hass(hass)
    resultat = await _reconfigurer(hass, entree, {CONF_HOST: f"http://{NOUVEL_HOTE}/", CONF_USERNAME: "essai"})
    assert resultat["type"] is FlowResultType.ABORT and resultat["reason"] == "already_configured"
    assert entree.data[CONF_HOST] == HOTE


def thermostat(hass, entree, index):
    return entite(hass, entree, f"thermostat_{index}")


async def _appeler(hass, domaine, service, donnees):
    await hass.services.async_call(domaine, service, donnees, blocking=True)


async def test_thermostats_et_chauffe_eau_crees(hass, aioclient_mock):
    carte_reglable(aioclient_mock)
    entree = await installer(hass, aioclient_mock, reglable=True)
    registre = er.async_get(hass)
    climats = [e.entity_id for e in er.async_entries_for_config_entry(registre, entree.entry_id)
               if e.domain == "climate"]
    assert sorted(climats) == sorted([thermostat(hass, entree, 0), thermostat(hass, entree, 1)])
    assert thermostat(hass, entree, 6) is None
    assert entite(hass, entree, "chauffe_eau_6") is not None
    assert hass.states.get(thermostat(hass, entree, 0)).name == "SolisArt Thermostat RDC"
    assert hass.states.get(entite(hass, entree, "chauffe_eau_6")).name == "SolisArt Hot water"


async def test_thermostat_lu_sur_la_carte(hass, aioclient_mock):
    carte_reglable(aioclient_mock)
    entree = await installer(hass, aioclient_mock, reglable=True)
    etat = hass.states.get(thermostat(hass, entree, 0))
    assert etat.state == "heat"
    assert etat.attributes["preset_mode"] == "soleil_appoint"
    assert etat.attributes["preset_modes"] == ["soleil", "soleil_appoint"]
    assert etat.attributes["temperature"] == 18.5
    assert (etat.attributes["min_temp"], etat.attributes["max_temp"]) == (10, 40)
    assert etat.attributes["consigne_reduit"] == 18.0
    assert etat.attributes["current_temperature"] is None


async def test_sonde_choisie_dans_les_options(hass, aioclient_mock):
    carte_reglable(aioclient_mock)
    entree = await installer(hass, aioclient_mock, reglable=True)
    sonde = entite(hass, entree, "t11")
    resultat = await hass.config_entries.options.async_init(entree.entry_id)
    assert resultat["description_placeholders"] == {"zones": "1 : RDC, 2 : Etage"}
    assert {str(c) for c in resultat["data_schema"].schema} >= {"sonde_zone_0", "sonde_zone_1", "sonde_zone_6"}
    await hass.config_entries.options.async_configure(resultat["flow_id"], {
        CONF_INTERVALLE_ETAT: 30, CONF_INTERVALLE_REGLAGES: 300, "sonde_zone_0": sonde})
    await hass.async_block_till_done()
    assert hass.states.get(thermostat(hass, entree, 0)).attributes["current_temperature"] == 23.0
    hass.states.async_set(sonde, "21.5", hass.states.get(sonde).attributes)
    await hass.async_block_till_done()
    assert hass.states.get(thermostat(hass, entree, 0)).attributes["current_temperature"] == 21.5
    assert hass.states.get(thermostat(hass, entree, 1)).attributes["current_temperature"] is None


async def test_thermostat_arret_puis_rallume_avec_le_dernier_preset(hass, aioclient_mock):
    recus = carte_reglable(aioclient_mock)
    entree = await installer(hass, aioclient_mock, reglable=True)
    cible = {"entity_id": thermostat(hass, entree, 0)}
    await _appeler(hass, "climate", "set_preset_mode", {**cible, "preset_mode": "soleil"})
    await _appeler(hass, "climate", "set_hvac_mode", {**cible, "hvac_mode": "off"})
    assert hass.states.get(cible["entity_id"]).state == "off"
    await _appeler(hass, "climate", "turn_on", cible)
    assert [b"U06_0=1&" in r for r in recus] == [True, False, True]
    assert b"U06_0=0&" in recus[1]
    etat = hass.states.get(cible["entity_id"])
    assert (etat.state, etat.attributes["preset_mode"]) == ("heat", "soleil")


async def test_thermostat_consigne_et_mode_en_un_envoi(hass, aioclient_mock):
    recus = carte_reglable(aioclient_mock)
    entree = await installer(hass, aioclient_mock, reglable=True)
    await _appeler(hass, "climate", "set_temperature",
                   {"entity_id": thermostat(hass, entree, 1), "temperature": 21, "hvac_mode": "heat"})
    assert len(recus) == 1 and b"U09_1=21.0&" in recus[0] and b"U06_1=2&" in recus[0]
    assert hass.states.get(thermostat(hass, entree, 1)).attributes["temperature"] == 21.0
    assert hass.states.get(entite(hass, entree, "U09_1")).state == "21.0"


async def test_thermostat_consigne_d_une_zone_arretee_refusee(hass, aioclient_mock):
    recus = carte_reglable(aioclient_mock)
    entree = await installer(hass, aioclient_mock, reglable=True)
    await _appeler(hass, "climate", "set_hvac_mode", {"entity_id": thermostat(hass, entree, 0), "hvac_mode": "off"})
    with pytest.raises(ServiceValidationError) as err:
        await _appeler(hass, "climate", "set_temperature", {"entity_id": thermostat(hass, entree, 0), "temperature": 20})
    assert err.value.translation_key == "refus_champs_desactives"
    assert len(recus) == 1
    await _appeler(hass, "climate", "set_temperature",
                   {"entity_id": thermostat(hass, entree, 0), "temperature": 20, "hvac_mode": "heat"})
    assert len(recus) == 2 and b"U09_0=20.0&" in recus[1] and b"U06_0=2&" in recus[1]


async def test_chauffe_eau(hass, aioclient_mock):
    recus = carte_reglable(aioclient_mock)
    entree = await installer(hass, aioclient_mock, reglable=True)
    cible = {"entity_id": entite(hass, entree, "chauffe_eau_6")}
    etat = hass.states.get(cible["entity_id"])
    assert etat.state == "performance" and etat.attributes["temperature"] == 50.0
    assert etat.attributes["operation_list"] == ["off", "eco", "performance"]
    assert (etat.attributes["min_temp"], etat.attributes["max_temp"]) == (30, 80)
    await _appeler(hass, "water_heater", "set_operation_mode", {**cible, "operation_mode": "eco"})
    await _appeler(hass, "water_heater", "set_temperature", {**cible, "temperature": 55})
    await _appeler(hass, "water_heater", "turn_off", cible)
    await _appeler(hass, "water_heater", "turn_on", cible)
    assert b"U06_6=1&" in recus[0] and b"U09_6=55.0&" in recus[1]
    assert b"U06_6=0&" in recus[2] and b"U06_6=1&" in recus[3]
    assert hass.states.get(cible["entity_id"]).state == "eco"


@pytest.mark.parametrize(("domaine", "cle", "mode"), [
    ("climate", "hvac_mode", "cool"),
    ("water_heater", "operation_mode", "electric"),
])
async def test_consigne_avec_mode_inconnu_refusee(hass, aioclient_mock, domaine, cle, mode):
    """Un mode hors liste joint à une consigne est refusé sans rien écrire : Home Assistant
    ne le contrôle que pour le service de mode seul."""
    recus = carte_reglable(aioclient_mock)
    entree = await installer(hass, aioclient_mock, reglable=True)
    cible = thermostat(hass, entree, 0) if domaine == "climate" else entite(hass, entree, "chauffe_eau_6")
    with pytest.raises(ServiceValidationError) as err:
        await _appeler(hass, domaine, "set_temperature", {"entity_id": cible, "temperature": 20, cle: mode})
    assert err.value.translation_key == "mode_non_pris_en_charge"
    assert err.value.translation_placeholders["mode"] == mode
    assert recus == []


NOMS_DEPRECIES = ("current_temperature", "target_temperature", "temperature_unit", "_attr_temperature_unit")


def test_noms_de_temperature_selon_la_version():
    """Sous Home Assistant 2026.11 et après, seuls les noms native_* sont fournis ; avant,
    les anciens noms le sont aussi, car ce sont les seuls que ces versions lisent."""
    from homeassistant.components.climate import ClimateEntity
    from homeassistant.components.water_heater import WaterHeaterEntity

    from custom_components.solisart.climate import SolisartThermostat
    from custom_components.solisart.entity import API_NATIVE
    from custom_components.solisart.water_heater import SolisartChauffeEau

    for classe, base in ((SolisartThermostat, ClimateEntity), (SolisartChauffeEau, WaterHeaterEntity)):
        assert API_NATIVE == hasattr(base, "native_current_temperature")
        propres = set().union(*(vars(k) for k in classe.__mro__[:classe.__mro__.index(base)]))
        assert {"native_current_temperature", "native_target_temperature",
                "_attr_native_temperature_unit"} <= propres
        assert bool(propres & set(NOMS_DEPRECIES)) == (not API_NATIVE)


def test_aucun_avertissement_de_nom_deprecie():
    """Home Assistant signale les noms dépréciés à la création des classes, donc à
    l'import : les modules sont importés dans un interpréteur neuf."""
    import os
    import subprocess
    import sys

    racine = Path(__file__).parents[2]
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(p for p in (str(racine), env.get("PYTHONPATH")) if p)
    r = subprocess.run([sys.executable, "-c",
                        "import logging; logging.basicConfig(level=logging.WARNING); "
                        "import custom_components.solisart.climate, custom_components.solisart.water_heater"],
                       cwd=racine, env=env, capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 0, r.stderr
    signales = [ligne for ligne in r.stderr.splitlines() if "deprecated" in ligne and "solisart" in ligne]
    assert signales == [], r.stderr


async def test_thermostat_bloque_sur_version_non_testee(hass, aioclient_mock):
    recus = carte_reglable(aioclient_mock, versions=VERSION_INCONNUE)
    entree = await installer(hass, aioclient_mock, reglable=True)
    for domaine, service, donnees in (
            ("climate", "set_preset_mode", {"entity_id": thermostat(hass, entree, 0), "preset_mode": "soleil"}),
            ("water_heater", "set_temperature", {"entity_id": entite(hass, entree, "chauffe_eau_6"), "temperature": 55})):
        with pytest.raises(HomeAssistantError) as err:
            await _appeler(hass, domaine, service, donnees)
        assert err.value.translation_key == "version_non_testee"
    assert recus == []


def horloge_carte(date, heure):
    return f"<response>\t\r\n<date>{date}</date>\r\n<time>{heure}</time>\r\n</response>".encode()


async def test_periode_en_cours_a_l_heure_de_la_carte(hass, aioclient_mock):
    entree = await installer(hass, aioclient_mock)
    periode = lambda index: hass.states.get(entite(hass, entree, f"periode_{index}"))  # noqa: E731
    assert periode(0).state == "confort"
    assert periode(0).name == "SolisArt Current slot RDC"
    assert periode(6).name == "SolisArt Hot water current slot"
    assert periode(0).attributes["options"] == ["confort", "reduit"]
    carte(aioclient_mock, horloge_corps=horloge_carte("lun. 19 oct. 26", "00:45:10"))
    await entree.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert periode(0).state == "reduit"


async def test_periode_indisponible_sans_horloge(hass, aioclient_mock):
    entree = await installer(hass, aioclient_mock, horloge=500)
    assert hass.states.get(entite(hass, entree, "periode_0")).state == STATE_UNAVAILABLE
    assert hass.states.get(entite(hass, entree, "t1")).state == "53.4"
    carte(aioclient_mock)
    await entree.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(entite(hass, entree, "periode_0")).state == "confort"


async def test_periode_suit_le_planning_ecrit(hass, aioclient_mock):
    carte_reglable(aioclient_mock)
    entree = await installer(hass, aioclient_mock, reglable=True)
    await _appeler(hass, "text", "set_value", {"entity_id": entite(hass, entree, "planning_0_0"), "value": ""})
    assert hass.states.get(entite(hass, entree, "periode_0")).state == "reduit"


async def test_reglages_injoignables_au_demarrage_reessaye(hass, aioclient_mock):
    entree = await installer(hass, aioclient_mock, param=500)
    assert entree.state is ConfigEntryState.SETUP_RETRY
    carte(aioclient_mock)
    await hass.config_entries.async_reload(entree.entry_id)
    await hass.async_block_till_done()
    assert entree.state is ConfigEntryState.LOADED
    assert thermostat(hass, entree, 0) is not None


async def test_page_de_reglages_inattendue_garde_les_mesures(hass, aioclient_mock):
    entree = await installer(hass, aioclient_mock, param_corps=b"<html><body>Autre</body></html>")
    assert entree.state is ConfigEntryState.LOADED
    assert hass.states.get(entite(hass, entree, "t1")).state == "53.4"
    assert thermostat(hass, entree, 0) is None


async def test_sondes_gardees_quand_l_entree_n_est_pas_chargee(hass, aioclient_mock):
    options = {CONF_INTERVALLE_ETAT: 30, CONF_INTERVALLE_REGLAGES: 300, "sonde_zone_0": "sensor.salon"}
    entree = await installer(hass, aioclient_mock, options=options)
    await hass.config_entries.async_unload(entree.entry_id)
    resultat = await hass.config_entries.options.async_init(entree.entry_id)
    assert not {str(c) for c in resultat["data_schema"].schema} & {"sonde_zone_0"}
    await hass.config_entries.options.async_configure(
        resultat["flow_id"], {CONF_INTERVALLE_ETAT: 45, CONF_INTERVALLE_REGLAGES: 300})
    assert entree.options == {**options, CONF_INTERVALLE_ETAT: 45, CONF_ECRITURE_VERSION_NON_TESTEE: False}


async def test_sonde_retiree_quand_les_zones_sont_proposees(hass, aioclient_mock):
    options = {CONF_INTERVALLE_ETAT: 30, CONF_INTERVALLE_REGLAGES: 300, "sonde_zone_0": "sensor.salon"}
    entree = await installer(hass, aioclient_mock, options=options)
    resultat = await hass.config_entries.options.async_init(entree.entry_id)
    await hass.config_entries.options.async_configure(
        resultat["flow_id"], {CONF_INTERVALLE_ETAT: 30, CONF_INTERVALLE_REGLAGES: 300})
    assert "sonde_zone_0" not in entree.options


async def test_erreur_imprevue_rendue_a_l_appelant(hass, aioclient_mock):
    carte_reglable(aioclient_mock)
    entree = await installer(hass, aioclient_mock, reglable=True)
    with patch.object(entree.runtime_data.client, "ecrire_reglages", side_effect=RuntimeError("panne")):
        with pytest.raises(HomeAssistantError) as err:
            await asyncio.wait_for(_appeler(hass, "number", "set_value",
                                            {"entity_id": entite(hass, entree, "U09_6"), "value": 52}), 5)
    assert err.value.translation_key == "ecriture_imprevue"


async def test_ecriture_en_cours_annulee_au_dechargement(hass, aioclient_mock):
    carte_reglable(aioclient_mock)
    entree = await installer(hass, aioclient_mock, reglable=True)
    partie = asyncio.Event()

    async def sans_fin(*_args):
        partie.set()
        await asyncio.Event().wait()

    with patch.object(entree.runtime_data.client, "ecrire_reglages", side_effect=sans_fin):
        appel = hass.async_create_task(_appeler(hass, "number", "set_value",
                                                {"entity_id": entite(hass, entree, "U09_6"), "value": 52}))
        await asyncio.wait_for(partie.wait(), 5)
        await hass.config_entries.async_unload(entree.entry_id)
        with pytest.raises(HomeAssistantError) as err:
            await asyncio.wait_for(appel, 5)
    assert err.value.translation_key == "ecriture_annulee"


async def test_migration_retire_l_adresse_comme_identifiant(hass, aioclient_mock):
    carte(aioclient_mock)
    entree = MockConfigEntry(domain=DOMAIN, data=DONNEES, unique_id=f"http://{HOTE}", minor_version=1)
    entree.add_to_hass(hass)
    await hass.config_entries.async_setup(entree.entry_id)
    await hass.async_block_till_done()
    assert entree.state is ConfigEntryState.LOADED
    assert (entree.unique_id, entree.minor_version) == (None, 2)
