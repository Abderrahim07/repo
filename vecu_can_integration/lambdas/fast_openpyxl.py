"""
fast_openpyxl.py — accélère l'écriture de classeurs avec beaucoup de cellules stylées.

openpyxl recalcule une empreinte (hash) du style à CHAQUE affectation cell.font / fill / border / alignment.
Pour une KMatrix de ~4 500 signaux, c'est ~1,2 million de recalculs : ~20 s de recalculs sur une Lambda.
Les scripts dbc_to_excel / excel_to_kmatrix réutilisent les mêmes objets de style (constantes de module) :
on mémorise donc l'indice obtenu pour chaque objet. Résultat identique (vérifié cellule par cellule), environ 40 % plus rapide.

À importer UNE FOIS, avant d'écrire un classeur :  import fast_openpyxl
"""
from openpyxl.styles import styleable
from openpyxl.styles.cell_style import StyleArray

_original = styleable.StyleDescriptor.__set__


def _fast_set(self, instance, value):
    coll = getattr(instance.parent.parent, self.collection)
    cache = coll.__dict__.setdefault("_fast_idx", {})       # un cache par classeur et par collection
    hit = cache.get(id(value))
    if hit is None or hit[1] is not value:                  # on garde la référence : l'id ne peut pas être réutilisé
        hit = (coll.add(value), value)
        cache[id(value)] = hit
    if not getattr(instance, "_style"):
        instance._style = StyleArray()
    setattr(instance._style, self.key, hit[0])


styleable.StyleDescriptor.__set__ = _fast_set
