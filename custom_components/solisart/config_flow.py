"""Ajout de la carte depuis l'interface de Home Assistant."""
from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntryState, ConfigFlow, ConfigFlowResult, OptionsFlowWithReload
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import EntitySelector, EntitySelectorConfig

from .analyse import PageInattendue
from .api import AuthentificationRefusee, CarteInjoignable, ReponseEnErreur, SolisartClient, adresse_de_base
from .const import (
    CONF_ECRITURE_VERSION_NON_TESTEE,
    CONF_INTERVALLE_ETAT,
    CONF_INTERVALLE_REGLAGES,
    DOMAIN,
    FABRICANT,
    INTERVALLE_ETAT,
    INTERVALLE_ETAT_MIN,
    INTERVALLE_REGLAGES,
    INTERVALLE_REGLAGES_MIN,
    PREFIXE_SONDE,
    cle_sonde,
)

_LOGGER = logging.getLogger(__name__)

SCHEMA_IDENTIFIANT = {
    vol.Required(CONF_USERNAME): str,
    vol.Required(CONF_PASSWORD): str,
}


async def essayer(hass: HomeAssistant, hote: str, utilisateur: str, mot_de_passe: str) -> str | None:
    """Lit les deux pages de la carte. Rend la clé d'erreur à afficher, ou None.
    La cause exacte d'un échec de lecture va au journal."""
    client = SolisartClient(async_get_clientsession(hass), hote, utilisateur, mot_de_passe)
    try:
        await client.lire_etat()
        await client.lire_reglages()
    except AuthentificationRefusee:
        return "invalid_auth"
    except ReponseEnErreur as err:
        _LOGGER.warning("La carte répond par une erreur : %s", err)
        return "http_error"
    except CarteInjoignable as err:
        _LOGGER.warning("La carte ne répond pas : %s", err)
        return "cannot_connect"
    except PageInattendue as err:
        _LOGGER.warning("Page de la carte non reconnue : %s", err)
        return "not_solisart"
    return None


class SolisartConfigFlow(ConfigFlow, domain=DOMAIN):
    """Adresse de la carte et identifiant de son interface web."""

    VERSION = 1
    MINOR_VERSION = 2

    def _adresse_prise(self, base: str, sauf: str | None = None) -> bool:
        """Vrai si une autre entrée vise déjà la carte de cette adresse de base. La carte
        n'expose aucun numéro de série : l'adresse sert au contrôle des doublons, pas
        d'identifiant unique à l'entrée."""
        return any(adresse_de_base(autre.data[CONF_HOST]).lower() == base
                   for autre in self._async_current_entries(include_ignore=False)
                   if autre.entry_id != sauf)

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        erreurs: dict[str, str] = {}
        if user_input is not None:
            if self._adresse_prise(adresse_de_base(user_input[CONF_HOST]).lower()):
                return self.async_abort(reason="already_configured")
            erreur = await essayer(self.hass, user_input[CONF_HOST],
                                   user_input[CONF_USERNAME], user_input[CONF_PASSWORD])
            if erreur is None:
                return self.async_create_entry(title=f"{FABRICANT} ({user_input[CONF_HOST]})",
                                               data=user_input)
            erreurs["base"] = erreur
        schema = vol.Schema({vol.Required(CONF_HOST): str, **SCHEMA_IDENTIFIANT})
        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(schema, user_input or {}),
            errors=erreurs,
        )

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        entree = self._get_reauth_entry()
        erreurs: dict[str, str] = {}
        if user_input is not None:
            erreur = await essayer(self.hass, entree.data[CONF_HOST],
                                   user_input[CONF_USERNAME], user_input[CONF_PASSWORD])
            if erreur is None:
                return self.async_update_reload_and_abort(entree, data_updates=user_input)
            erreurs["base"] = erreur
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema(SCHEMA_IDENTIFIANT),
            description_placeholders={"host": entree.data[CONF_HOST]},
            errors=erreurs,
        )

    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Change l'adresse ou l'identifiant d'une carte déjà ajoutée. Les entités gardent
        leur identifiant (fondé sur l'entrée, pas sur l'adresse), donc leur historique.
        Un mot de passe laissé vide garde celui enregistré."""
        entree = self._get_reconfigure_entry()
        erreurs: dict[str, str] = {}
        if user_input is not None:
            donnees = {**user_input,
                       CONF_PASSWORD: user_input.get(CONF_PASSWORD) or entree.data[CONF_PASSWORD]}
            if self._adresse_prise(adresse_de_base(donnees[CONF_HOST]).lower(), sauf=entree.entry_id):
                return self.async_abort(reason="already_configured")
            erreur = await essayer(self.hass, donnees[CONF_HOST],
                                   donnees[CONF_USERNAME], donnees[CONF_PASSWORD])
            if erreur is None:
                return self.async_update_reload_and_abort(
                    entree, title=f"{FABRICANT} ({donnees[CONF_HOST]})",
                    data_updates=donnees)
            erreurs["base"] = erreur
        schema = vol.Schema({
            vol.Required(CONF_HOST): str,
            vol.Required(CONF_USERNAME): str,
            vol.Optional(CONF_PASSWORD): str,
        })
        suggestions = {CONF_HOST: entree.data[CONF_HOST], CONF_USERNAME: entree.data[CONF_USERNAME],
                       **{k: v for k, v in (user_input or {}).items() if k != CONF_PASSWORD}}
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(schema, suggestions),
            errors=erreurs,
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry) -> SolisartOptionsFlow:
        return SolisartOptionsFlow()


class SolisartOptionsFlow(OptionsFlowWithReload):
    """Rythme de lecture des deux pages, autorisation d'écrire sur une version de la
    carte non testée (désactivée par défaut), et sonde de température de chaque zone
    présente pour les entités climate et water_heater (aucune par défaut). Home Assistant
    recharge l'entrée quand une option change."""

    _sondes_proposees = False

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Formulaire des options. Les sondes ne sont proposées que si les zones ont pu
        être lues ; sinon les sondes déjà choisies sont gardées telles quelles."""
        options = self.config_entry.options
        if user_input is not None:
            if not self._sondes_proposees:
                gardees = {cle: valeur for cle, valeur in options.items() if cle.startswith(PREFIXE_SONDE)}
                user_input = {**gardees, **user_input}
            return self.async_create_entry(data=user_input)
        schema = vol.Schema({
            vol.Required(CONF_INTERVALLE_ETAT,
                         default=options.get(CONF_INTERVALLE_ETAT, INTERVALLE_ETAT)):
                vol.All(vol.Coerce(int), vol.Range(min=INTERVALLE_ETAT_MIN)),
            vol.Required(CONF_INTERVALLE_REGLAGES,
                         default=options.get(CONF_INTERVALLE_REGLAGES, INTERVALLE_REGLAGES)):
                vol.All(vol.Coerce(int), vol.Range(min=INTERVALLE_REGLAGES_MIN)),
            vol.Required(CONF_ECRITURE_VERSION_NON_TESTEE,
                         default=options.get(CONF_ECRITURE_VERSION_NON_TESTEE, False)): bool,
        })
        zones = self._zones()
        self._sondes_proposees = bool(zones)
        sonde = EntitySelector(EntitySelectorConfig(domain="sensor", device_class="temperature"))
        schema = schema.extend({
            vol.Optional(cle_sonde(zone.index),
                         description={"suggested_value": options.get(cle_sonde(zone.index))}): sonde
            for zone in zones
        })
        noms = ", ".join(f"{zone.index + 1} : {zone.libelle or zone.index + 1}"
                         for zone in zones if not zone.eau_chaude)
        return self.async_show_form(step_id="init", data_schema=schema,
                                    description_placeholders={"zones": noms or "-"})

    def _zones(self):
        """Zones lues sur la carte, ou aucune si l'entrée n'est pas chargée."""
        entree = self.config_entry
        if entree.state is not ConfigEntryState.LOADED or entree.runtime_data.data.reglages is None:
            return []
        return entree.runtime_data.data.reglages.zones
