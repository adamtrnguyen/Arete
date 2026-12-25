"""Custom Arete actions: filtered queues, home decks, model metadata, retype, FSRS stats."""

import logging

import anki.utils
from anki.cards import Card
from anki.errors import NotFoundError

from . import util

logger = logging.getLogger("arete_ankiconnect")


class AreteActions:
    """Arete-specific AnkiConnect actions for sync, topological queues, and FSRS stats."""

    @staticmethod
    def _validateCardIds(cids):
        if not isinstance(cids, list) or not cids:
            raise Exception("No card IDs provided")
        for cid in cids:
            if type(cid) is not int:
                raise Exception(f"invalid card id: {cid!r}")

    @staticmethod
    def _ensureFilteredDeck(col, name):
        did = col.decks.id(name, create=False)
        if did:
            deck = col.decks.get(did)
            if not deck or not deck.get("dyn"):
                raise Exception(f"Deck '{name}' exists and is not a filtered deck")
            col.sched.empty_filtered_deck(did)
        else:
            did = col.decks.new_filtered(name)

        deck = col.decks.get(did)
        if deck is None:
            raise Exception(f"Deck '{name}' could not be loaded")
        return did, deck

    @staticmethod
    def _applyFilteredDeckOrder(col, did, cids):
        # Enforce topological order via strictly negative ascending due values so
        # `due <= col.sched.today` holds for review/day-learn/reschedule=False cards in
        # collections of any age. Skip intraday learning cards (`queue == 1`) and cards
        # whose original due was not backed up (`odue == 0`, e.g. day-0 cards) so
        # `empty_filtered_deck` restores original scheduling losslessly.
        base = -max(200_000, len(cids) + 100_000)
        pulled: dict[int, Card] = {}
        for i, cid in enumerate(cids):
            try:
                card = col.get_card(cid)
            except NotFoundError:
                continue  # Card may not exist
            if card.did == did and card.queue != 1 and card.odue != 0:
                card.due = base + i
                pulled[card.id] = card

        if not pulled:
            return
        try:
            col.update_cards(list(pulled.values()))
        except Exception as e:
            logger.warning("createFilteredDeck batch update_cards failed: %s", e)
            for card in pulled.values():
                try:
                    col.update_card(card)
                except Exception as item_err:
                    logger.warning(
                        "createFilteredDeck update_card(%s) failed: %s",
                        card.id,
                        item_err,
                    )

    def _classifyHomeDeckCards(self, cards, did):
        queued: dict[int, Card] = {}
        loose: list[int] = []
        seen_loose: set[int] = set()
        for cid in cards:
            if type(cid) is not int:
                raise Exception(f"invalid card id: {cid!r}")
            card = self.getCard(cid)
            if card.odid:
                if card.odid != did and card.id not in queued:
                    card.odid = did
                    queued[card.id] = card
            elif card.did != did and card.id not in seen_loose:
                seen_loose.add(card.id)
                loose.append(card.id)
        return queued, loose

    @util.api()
    def createFilteredDeck(self, name, cids, reschedule=True):
        """Create or rebuild a filtered deck with cards in the specified CID order."""
        self._validateCardIds(cids)
        col = self.collection()
        pos = col.add_custom_undo_entry("Build Filtered Deck")
        try:
            did, deck = self._ensureFilteredDeck(col, name)

            unique_cids = list(dict.fromkeys(cids))
            query = "cid:" + ",".join(str(cid) for cid in unique_cids)
            deck["terms"] = [[query, len(unique_cids), 0]]  # [query, limit, order=oldest]
            deck["resched"] = reschedule
            col.decks.save(deck)

            col.sched.rebuild_filtered_deck(did)
            self._applyFilteredDeckOrder(col, did, cids)
        finally:
            col.merge_undo_entries(pos)
        self.scheduleRefresh()
        return did

    def _deck_name(self, did, cache):
        """Return cached deck name for `did`, or None if the deck no longer exists."""
        if did not in cache:
            deck = self.decks().get(did, default=False)
            cache[did] = deck["name"] if deck else None
        return cache[did]

    def _home_deck_entry(self, cid, rows, names):
        """Build the `getHomeDecks` dict for one card id, or None when absent."""
        if type(cid) is not int or cid not in rows:
            return None
        did, odid, ord_ = rows[cid]
        if odid:
            return {
                "homeDeck": self._deck_name(odid, names),
                "filteredDeck": self._deck_name(did, names),
                "ord": ord_,
            }
        return {"homeDeck": self._deck_name(did, names), "filteredDeck": None, "ord": ord_}

    @util.api()
    def getHomeDecks(self, cards):
        """Per card id, in order: the deck it belongs to and the filtered deck it sits in.

        `{"homeDeck": name, "filteredDeck": name or None}`; a card queued in a filtered
        deck belongs to the deck it returns to (`odid`). A deck that no longer exists has
        the name None. A card the collection does not hold gets None. One query.
        """
        ids = [cid for cid in cards if type(cid) is int]
        rows = {}
        if ids:
            for cid, did, odid, ord_ in self.database().all(
                f"select id, did, odid, ord from cards where id in {anki.utils.ids2str(ids)}"
            ):
                rows[cid] = (did, odid, ord_)
        names = {}
        return [self._home_deck_entry(cid, rows, names) for cid in cards]

    @util.api()
    def setHomeDeck(self, cards=None, deck=None, notes=None):
        """File the cards under an existing deck without taking any out of a filtered deck.

        A card queued in a filtered deck gets the deck as the one it returns to (`odid`)
        and stays queued; any other card moves to it (`did`). Due dates, queues and the
        rest of the scheduling are untouched. When `notes` is also given, every current
        card belonging to those note IDs is filed too (catching cards generated by an
        earlier retype or field edit in the same sync).
        """
        col = self.collection()
        did = col.decks.id(deck, create=False)
        deck_dict = col.decks.get(did, default=False) if did else None
        if not did or deck_dict is None:
            raise Exception(f"deck was not found: {deck}")
        if deck_dict.get("dyn"):
            raise Exception(f"cannot set a filtered deck as home deck: {deck}")

        all_cards = list(cards) if cards is not None else []
        if notes:
            unique_nids = self._validateNoteIds(notes)
            note_cids = self.database().list(
                f"select id from cards where nid in {anki.utils.ids2str(unique_nids)}"
            )
            all_cards = list(dict.fromkeys([*all_cards, *note_cids]))

        queued, loose = self._classifyHomeDeckCards(all_cards, did)

        if queued or loose:
            pos = col.add_custom_undo_entry("Set Home Deck")
            try:
                if queued:
                    col.update_cards(list(queued.values()))
                if loose:
                    col.set_deck(loose, int(did))
            finally:
                col.merge_undo_entries(pos)
            self.scheduleRefresh()

    @util.api()
    def getModelInfo(self, models):
        """Per note type: canonical name, kind (0 standard, 1 cloze), fields, template count.

        A name the collection does not hold gets None.
        """
        result = {}
        for modelName in models:
            model = self.collection().models.by_name(modelName)
            if model is None:
                result[modelName] = None
                continue
            result[modelName] = {
                "name": model["name"],
                "type": model["type"],
                "fields": [field["name"] for field in model["flds"]],
                "templates": len(model["tmpls"]),
            }
        return result

    @staticmethod
    def _validateNoteIds(notes):
        if not isinstance(notes, list) or not notes:
            raise Exception("no notes provided")
        for nid in notes:
            if type(nid) is not int:
                raise Exception(f"invalid note id: {nid!r}")
        return list(dict.fromkeys(notes))

    @staticmethod
    def _validateNewFields(newFields, modelName, old_count, new_count):
        if not isinstance(newFields, list) or len(newFields) != new_count:
            raise Exception(f"newFields length must match {modelName} field count ({new_count})")
        for idx in newFields:
            if type(idx) is not int or idx < -1 or idx >= old_count:
                raise Exception(f"invalid field mapping index: {idx!r}")

    @util.api()
    def changeNoteType(self, notes, modelName, newFields):
        """Convert notes of one type to modelName in place; cards and reviews are kept.

        newFields: for each field of modelName, the index of the old field it takes, or -1.
        """
        unique_nids = self._validateNoteIds(notes)
        if not isinstance(modelName, str):
            raise Exception(f"invalid model name: {modelName!r}")
        col = self.collection()
        new_type = col.models.by_name(modelName)
        if new_type is None:
            raise Exception(f"model was not found: {modelName}")
        old_ids = {self.getNote(nid).mid for nid in unique_nids}
        if len(old_ids) != 1:
            raise Exception("changeNoteType takes notes of one type at a time")
        old_id = old_ids.pop()
        old_type = col.models.get(old_id)
        if old_type is None:
            raise Exception(f"source model was not found: {old_id}")
        self._validateNewFields(newFields, modelName, len(old_type["flds"]), len(new_type["flds"]))
        if old_id == new_type["id"] and newFields == list(range(len(new_type["flds"]))):
            return True
        if new_type.get("type") != 1:
            n_templates = len(new_type["tmpls"])
            ords = self.database().list(
                f"select distinct ord from cards where nid in {anki.utils.ids2str(unique_nids)}"
            )
            if any(ord_ >= n_templates for ord_ in ords):
                raise Exception(f"changing note type to {modelName} would delete existing cards")
        info = col.models.change_notetype_info(
            old_notetype_id=old_id, new_notetype_id=new_type["id"]
        )
        request = info.input
        request.note_ids.extend(unique_nids)
        request.new_fields[:] = newFields
        col.models.change_notetype_of_notes(request)
        self.scheduleRefresh()
        return True

    @util.api()
    def getFSRSStats(self, cards=None):
        """FSRS memory state per card: difficulty, stability, decay, retention, last review."""
        col = self.collection()
        result = []
        for cid in cards or []:
            item = {
                "cardId": cid,
                "difficulty": None,
                "stability": None,
                "decay": None,
                "desired_retention": None,
                "last_review_time": None,
            }
            try:
                int_cid = int(cid)
                item["cardId"] = int_cid
                card = col.get_card(int_cid)
                state = card.memory_state
            except Exception as e:
                item["error"] = str(e)
                card = None
                state = None
            if state:
                item["difficulty"] = state.difficulty
                item["stability"] = state.stability
            if card is not None:
                item["decay"] = getattr(card, "decay", None)
                item["desired_retention"] = getattr(card, "desired_retention", None)
                item["last_review_time"] = getattr(card, "last_review_time", None)
            result.append(item)
        return result
