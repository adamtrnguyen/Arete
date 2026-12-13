"""Deck, deck-config, and package import/export AnkiConnect actions."""

from anki.collection import (
    DeckIdLimit,
    ExportAnkiPackageOptions,
    ImportAnkiPackageRequest,
)
from anki.utils import int_time

from . import util


class DeckActions:
    """Deck management, deck config, and .apkg import/export actions."""

    def deckStatsToJson(self, due_tree):
        return {
            "deck_id": due_tree.deck_id,
            "name": due_tree.name,
            "new_count": due_tree.new_count,
            "learn_count": due_tree.learn_count,
            "review_count": due_tree.review_count,
            "total_in_deck": due_tree.total_in_deck,
        }

    def collectDeckTreeChildren(self, parent_node):
        allNodes = {parent_node.deck_id: parent_node}
        for child in parent_node.children:
            for deckId, childNode in self.collectDeckTreeChildren(child).items():
                allNodes[deckId] = childNode
        return allNodes

    @util.api()
    def deckNames(self):
        # What decks.allNames() returns, without its two deprecation warnings.
        names = self.decks().all_names_and_ids(skip_empty_default=False, include_filtered=True)
        return [name.name for name in names]

    @util.api()
    def deckNamesAndIds(self):
        return {
            entry.name: entry.id
            for entry in self.decks().all_names_and_ids(
                skip_empty_default=False, include_filtered=True
            )
        }

    @util.api()
    def deckNameFromId(self, deckId):
        deck = self.collection().decks.get(deckId)
        if deck is None:
            raise Exception(f"deck was not found: {deckId}")
        return deck["name"]

    @util.api()
    def getDecks(self, cards):
        decks = {}
        for card in cards:
            did = self.database().scalar("select did from cards where id=?", card)
            if did is None:
                continue
            deck_obj = self.decks().get(did, default=False)
            if deck_obj is None:
                continue
            deck = deck_obj["name"]
            if deck in decks:
                decks[deck].append(card)
            else:
                decks[deck] = [card]
        return decks

    @util.api()
    def createDeck(self, deck):
        did = self.decks().id(deck)
        self.scheduleRefresh()
        return did

    @util.api()
    def changeDeck(self, cards, deck):
        if not isinstance(cards, list) or not all(type(c) is int for c in cards):
            raise Exception("cards must be a list of integer card IDs")
        col = self.collection()
        did = col.decks.id(deck)
        if cards:
            col.set_deck(cards, int(did))
        self.scheduleRefresh()

    @util.api()
    def deleteDecks(self, decks, cardsToo=False):
        if not cardsToo:
            # Anki deletes a deck's cards with the deck, and its delete call takes no flag
            # to keep them, so a request to keep them is refused rather than ignored.
            raise Exception(
                "Cannot delete decks without deleting cards as well (pass cardsToo=True)"
            )
        deck_map = {
            entry.name: entry.id
            for entry in self.decks().all_names_and_ids(
                skip_empty_default=False, include_filtered=True
            )
        }
        dids = list(dict.fromkeys(deck_map[d] for d in decks if d in deck_map))
        if dids:
            self.decks().remove(dids)
            self.scheduleRefresh()

    @util.api()
    def getDeckConfig(self, deck):
        if deck not in self.deckNames():
            return False

        collection = self.collection()
        did = collection.decks.id(deck)
        return collection.decks.config_dict_for_deck_id(did)

    @util.api()
    def saveDeckConfig(self, config):
        collection = self.collection()

        config["id"] = int(config["id"])
        config["mod"] = int_time()
        config["usn"] = collection.usn()
        if config["id"] not in [c["id"] for c in collection.decks.all_config()]:
            return False
        try:
            collection.decks.update_config(config)
        except Exception:
            return False
        self.scheduleRefresh()
        return True

    @util.api()
    def setDeckConfigId(self, decks, configId):
        configId = int(configId)
        collection = self.collection()
        if configId not in [c["id"] for c in collection.decks.all_config()]:
            return False

        deck_dicts = []
        for deck in decks:
            did = collection.decks.id(deck, create=False)
            if not did:
                return False
            deck_dict = collection.decks.get(did, default=False)
            if deck_dict is None or deck_dict.get("dyn"):
                return False
            deck_dicts.append(deck_dict)

        for deck_dict in deck_dicts:
            try:
                collection.decks.set_config_id_for_deck_dict(deck_dict, configId)
            except Exception:
                return False

        if deck_dicts:
            self.scheduleRefresh()
        return True

    @util.api()
    def cloneDeckConfigId(self, name, cloneFrom="1"):
        configId = int(cloneFrom)
        collection = self.collection()
        if configId not in [c["id"] for c in collection.decks.all_config()]:
            return False

        config = collection.decks.get_config(configId)
        new_id = collection.decks.add_config_returning_id(name, config)
        self.scheduleRefresh()
        return new_id

    @util.api()
    def removeDeckConfigId(self, configId):
        configId = int(configId)
        collection = self.collection()
        if configId not in [c["id"] for c in collection.decks.all_config()]:
            return False

        collection.decks.remove_config(configId)
        self.scheduleRefresh()
        return True

    @util.api()
    def getDeckStats(self, decks):
        collection = self.collection()
        scheduler = self.scheduler()
        responseDict = {}
        deckIds = {did for d in decks if (did := collection.decks.id(d, create=False)) is not None}
        if not deckIds:
            return responseDict

        allDeckNodes = self.collectDeckTreeChildren(scheduler.deck_due_tree())
        for deckId, deckNode in allDeckNodes.items():
            if deckId in deckIds:
                responseDict[deckId] = self.deckStatsToJson(deckNode)
        return responseDict

    @util.api()
    def exportPackage(self, deck, path, includeSched=False):
        util.requirePackageFileAccess()
        safe_path = util.validatePackagePath(path, allow_existing=False)
        collection = self.collection()
        deck_dict = collection.decks.by_name(deck)
        if deck_dict is None:
            return False
        collection.export_anki_package(
            out_path=safe_path,
            options=ExportAnkiPackageOptions(
                with_scheduling=bool(includeSched),
                with_media=True,
            ),
            limit=DeckIdLimit(deck_dict["id"]),
        )
        return True

    @util.api()
    def importPackage(self, path):
        util.requirePackageFileAccess()
        safe_path = util.validatePackagePath(path, allow_existing=True)
        self.collection().import_anki_package(ImportAnkiPackageRequest(package_path=safe_path))
        self.scheduleRefresh()
        return True
