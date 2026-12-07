"""Oneplay — co se právě přehrává v aplikaci Oneplay (např. na Samsung TV).

Zdroj: řada „Pokračovat ve sledování“ na účtu. Na API se ptá jen tehdy, když
má TV nastavený zdroj Oneplay.

Tile[0] (nejvýš v řadě) NENÍ spolehlivě „to, co se hraje“ — ověřeno 2026-09-18
večer: probíhající živé vysílání (epgitem) se umí vyšvihnout na první místo, i
když ho nikdo nesleduje, a jeho `progress.position` zůstane stát na místě,
kde ho uživatel opustil (u Hokeje hodiny na 111 s). Proto se prochází víc
dlaždic a vybírá se ta, jejíž pozice se od minulého dotazu doopravdy posunula
— to platí i pro `epgitem`: dokud je TV naladěná na živý kanál, jeho pozice
poctivě roste s reálným časem, jakmile se přeladí, zamrzne (ověřeno na
přechodu Hokej → Ano, šéfe! → Ulice, vždy přesně v okamžiku přepnutí kanálu).
Vybraná dlaždice, u které dlouho (`STEJNE_VZDEJ_TO` dotazů) nic neroste, se
zahazuje, aby se sensor nezasekl navěky na starém pozastaveném pořadu, když
mezitím naskočí něco jiného živého.
"""
from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD, Platform
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import OneplayApi, OneplayError
from .const import (CONF_ACCOUNT_ID, CONF_DEVICE_ID, CONF_OWN_DEVICES, CONF_PROFILE_ID, CONF_TV_ENTITY,
                    CONF_TV_SOURCE, DEFAULT_TV_SOURCE, DOMAIN, SCAN_INTERVAL_S)

_LOGGER = logging.getLogger(__name__)
PLATFORMS = [Platform.SENSOR]
STEJNE_VZDEJ_TO = 5   # dotazů (~5 min) bez pohybu, než přestaneme trvat na staré pauze


def zbyva_dotazu(data: dict) -> int:
    """Kolik minutových dotazů ještě držet pořad, který zmizel z řady.

    Oneplay dlaždici vyhodí kolem 90 %, i když díl ještě běží (ověřeno
    2026-09-27 na Love Island: zmizel na 89 %). Zbytek odhadneme z pozice
    a procent, minimálně STEJNE_VZDEJ_TO.
    """
    poz, pct = data.get("pozice_s"), data.get("procenta")
    if not poz or not pct:
        return STEJNE_VZDEJ_TO
    return max(STEJNE_VZDEJ_TO, int(poz * (100 / pct - 1) / SCAN_INTERVAL_S) + 2)


def parse_tile(tile: dict) -> dict[str, Any]:
    tr = tile.get("tracking") or {}
    parent = tr.get("parent") or {}
    prog = tile.get("progress") or {}
    route = (tile.get("action") or {}).get("route") or {}
    img = ((tile.get("image") or {}).get("image") or "").replace("{WIDTH}x{HEIGHT}", "640x360")
    return {
        "nazev": parent.get("title") or tile.get("title") or tr.get("title"),
        "dil": tile.get("subTitle") if tr.get("type") == "episode" else None,
        "popis": tile.get("subTitle"),
        "serie": tr.get("season"),
        "cislo_dilu": tr.get("episodeNumber"),
        "typ": tr.get("type"),
        "kategorie": tr.get("category"),
        "content_id": tr.get("id"),
        "pozice_s": prog.get("position"),
        "procenta": prog.get("percent"),
        "obrazek": img or None,
        "odkaz": route.get("url"),
    }


class OneplayCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(hass, _LOGGER, name=DOMAIN, config_entry=entry,
                         update_interval=timedelta(seconds=SCAN_INTERVAL_S))
        d = entry.data
        o = {**d, **entry.options}
        self.api = OneplayApi(async_get_clientsession(hass), d[CONF_EMAIL], d[CONF_PASSWORD],
                              d.get(CONF_ACCOUNT_ID), o.get(CONF_PROFILE_ID), d.get(CONF_OWN_DEVICES))
        self.options = dict(entry.options)    # pro rozlišení změny nastavení od uložení zařízení
        self.tv_entity = o[CONF_TV_ENTITY]
        self.tv_source = o.get(CONF_TV_SOURCE, DEFAULT_TV_SOURCE)
        self.device_id = str(o.get(CONF_DEVICE_ID) or "")
        self._pozice: dict[str, tuple] = {}   # content_id -> (pozice, procenta) z minulého dotazu
        self._vybrany: str | None = None      # content_id dlaždice, kterou teď považujeme za „hraje se“
        self._stejne = 0                      # kolik dotazů po sobě se u vybrané dlaždice nic nezměnilo
        self._posledni: dict[str, Any] = {}   # data vybrané dlaždice z minula (pro dlaždici, co z řady zmizela)

    def _uloz_zarizeni(self) -> None:
        """Po novém přihlášení zapsat vlastní zařízení na účtu do config entry."""
        entry = self.config_entry
        if self.api.own_device_ids != entry.data.get(CONF_OWN_DEVICES):
            self.hass.config_entries.async_update_entry(
                entry, data={**entry.data, CONF_OWN_DEVICES: list(self.api.own_device_ids)})

    def tv_v_oneplay(self) -> bool:
        st = self.hass.states.get(self.tv_entity)
        return bool(st and st.state not in ("off", "unavailable", "unknown")
                    and st.attributes.get("source") == self.tv_source)

    async def _async_update_data(self) -> dict[str, Any]:
        aktivni = self.tv_v_oneplay()
        if not aktivni:
            # TV není v Oneplay — API se neptáme, jen shodíme „hraje“. Platí i pro
            # první refresh při startu HA: přihlášení přes websocket trvalo ~11 s
            # a brzdilo start (2026-12-07). Přepnutí TV na Oneplay spustí dotaz.
            self._pozice = {}
            self._vybrany = None
            self._posledni = {}
            return {**(self.data or {}), "hraje": False, "tv_v_oneplay": False}
        try:
            tiles = await self.api.continue_watching()
            devices = await self.api.devices_checked()
        except OneplayError as err:
            raise UpdateFailed(str(err)) from err
        except Exception as err:  # noqa: BLE001 — síť/timeout
            raise UpdateFailed(f"Oneplay nedostupný: {err}") from err
        self._uloz_zarizeni()

        if _LOGGER.isEnabledFor(logging.DEBUG):
            _LOGGER.debug("Oneplay dlaždice: %s", [
                ((t.get("tracking") or {}).get("id"), (t.get("progress") or {}).get("position"),
                 (t.get("progress") or {}).get("percent"), t.get("title"))
                for t in tiles[:10]])
        streamuje = [d.get("name") for d in devices if d.get("isStreaming")]
        # Vybrané zařízení (TV) na účtu streamuje? Bez výběru stačí jakékoli.
        tv_streamuje = any(d.get("isStreaming") and (not self.device_id or str(d.get("id")) == self.device_id)
                           for d in devices)

        # Mezi dlaždicemi vybrat tu, jejíž pozice se od minula doopravdy posunula
        # (viz poznámka nahoře — první místo si sem tam vezme živě běžící pořad,
        # na který se nikdo nedívá). Pozice se ukládá po desítkách sekund, proto
        # jeden stejný vzorek po sobě ještě neznamená pauzu daného pořadu.
        pozice_nyni: dict[str, tuple] = {}
        posunute: list[dict] = []
        for tile in tiles:
            cid = (tile.get("tracking") or {}).get("id")
            if not cid:
                continue
            prog = tile.get("progress") or {}
            klic = (prog.get("position"), prog.get("percent"))
            pozice_nyni.setdefault(cid, klic)
            if cid in self._pozice and klic != self._pozice[cid]:
                posunute.append(tile)
            elif self._pozice and cid not in self._pozice and tv_streamuje and tile is tiles[0]:
                # Nová dlaždice na prvním místě, a TV streamuje = právě spuštěný
                # pořad (nový díl). Nečekat další minutu na posun pozice
                # (2026-09-29, Love Island 20. díl: „hraje“ až po ~3 min).
                # Jen první místo: když Oneplay kolem 90 % vyhodí sledovaný díl,
                # zespodu do řady přisune jinou dlaždici — ta není nová
                # (2026-09-30, Love Island → Fazolčina kavárna, LED do bílé).
                posunute.append(tile)

        # Pozice může růst u víc dlaždic naráz (živé přenosy sledované jinde na
        # profilu — tablet, druhá TV). Držet se dlaždice, kterou už máme vybranou,
        # dokud roste; přejít jinam až když stála aspoň dva dotazy po sobě (jeden
        # stojící vzorek u VOD je jen zpožděné ukládání pozice). Při novém výběru
        # dostane přednost záznam (episode) před živým vysíláním.
        drzena = next((t for t in posunute if (t.get("tracking") or {}).get("id") == self._vybrany), None)
        # První dlaždice bez pozice při streamu TV = právě spuštěný díl, kterému
        # Oneplay pozici zatím neukládá (2026-10-05, Love Island 25. díl: pozice
        # None přes 10 min sledování, posun nešlo zachytit a „hraje“ bylo false).
        prvni = tiles[0] if tiles else {}
        bez_pozice = (tv_streamuje and prvni and (prvni.get("progress") or {}).get("position") is None
                      and (prvni.get("tracking") or {}).get("type") != "epgitem")
        if aktivni and drzena is not None:
            data = parse_tile(drzena)
            hraje, self._stejne = True, 0
        elif aktivni and bez_pozice and not posunute:
            data = parse_tile(prvni)
            self._vybrany, hraje, self._stejne = data.get("content_id"), True, 0
        elif aktivni and posunute and (not self._vybrany or self._stejne >= 1 or not any(
                (t.get("tracking") or {}).get("id") == self._vybrany for t in tiles)):
            nova = next((t for t in posunute if (t.get("tracking") or {}).get("type") != "epgitem"), posunute[0])
            data = parse_tile(nova)
            self._vybrany, hraje, self._stejne = data.get("content_id"), True, 0
        elif aktivni and self._vybrany and self._stejne < STEJNE_VZDEJ_TO and any(
                (t.get("tracking") or {}).get("id") == self._vybrany for t in tiles):
            # Nic se neposunulo, ale dlaždice, u které jsme to naposled viděli,
            # v řadě pořád je — bereme to jako pauzu na tom samém pořadu. Jen ne
            # navěky: po STEJNE_VZDEJ_TO dotazech bez pohybu to vzdáme (dole).
            data = parse_tile(next(t for t in tiles if (t.get("tracking") or {}).get("id") == self._vybrany))
            # Jeden stojící vzorek u VOD je často jen zpožděné ukládání pozice
            # (2026-09-29, SuperStar: 1837 s dva dotazy, pak zase +60 s) — pokud
            # minule hrálo, pauzu hlásit až při druhém stojícím vzorku.
            self._stejne += 1
            hraje = self._stejne == 1 and bool(self.data and self.data.get("hraje"))
        elif (aktivni and self._vybrany and self._posledni.get("content_id") == self._vybrany
              and self._stejne < zbyva_dotazu(self._posledni)
              and not any((t.get("tracking") or {}).get("id") == self._vybrany for t in tiles)):
            # Vybraný pořad z řady zmizel — Oneplay ho kolem 90 % považuje za
            # dokoukaný, i když ještě běží. Držet ho po odhadnutý zbytek; když
            # se mezitím posune něco jiného (další díl, jiný kanál), vezme to
            # větev s `posunute` výš.
            data = dict(self._posledni)
            self._stejne += 1
            hraje = True
        elif tiles:
            # Bez použitelné historie (start, nebo dávno zaseklá pauza) nevíme
            # jistě, co se hraje — bereme první dlaždici, ale bez tvrzení, že hraje.
            data = parse_tile(tiles[0])
            self._vybrany, hraje, self._stejne = None, False, 0
        else:
            data, hraje = {}, False

        # „Pokračovat ve sledování“ patří profilu, ne zařízení — pozici může posouvat
        # i tablet na stejném profilu. S vybraným zařízením hraje jen při jeho streamu.
        # Výjimka: vybrané zařízení občas ze seznamu streamujících vypadne, i když
        # dál hraje (2026-09-28, Love Island — pozice rostla, TV „nestreamovala“).
        # Když držená dlaždice pořád roste a nějaké zařízení streamuje, věřit pozici.
        if self.device_id and not tv_streamuje and not (drzena is not None and streamuje):
            hraje = False
        self._pozice = pozice_nyni if aktivni else {}
        self._posledni = dict(data) if self._vybrany else {}
        data.update({
            "hraje": hraje,
            "tv_v_oneplay": aktivni,
            "streamuje": streamuje,
            "tv_streamuje": tv_streamuje,
            "aktualizovano": dt_util.utcnow().isoformat(),
        })
        return data


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    coordinator = OneplayCoordinator(hass, entry)
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator

    @callback
    def _tv_zmena(event: Event) -> None:
        old, new = event.data.get("old_state"), event.data.get("new_state")
        src = lambda s: s and s.state not in ("off", "unavailable") and s.attributes.get("source")
        if src(old) != src(new):
            hass.async_create_task(coordinator.async_request_refresh())

    entry.async_on_unload(async_track_state_change_event(hass, [coordinator.tv_entity], _tv_zmena))
    entry.async_on_unload(entry.add_update_listener(_options_zmena))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def _options_zmena(hass: HomeAssistant, entry: ConfigEntry) -> None:
    # Listener volá i zápis vlastních zařízení do entry.data — reload jen při změně nastavení
    if dict(entry.options) != entry.runtime_data.options:
        await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
