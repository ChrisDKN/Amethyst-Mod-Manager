# Dragon Age: Inquisition mod formats

Reference for the two patch mod formats this handler has to support. The
readers live in `src/Utils/frostbite/` (`mods.py`, `db.py`, `binary.py`).

Inquisition runs on Frostbite 3 and has no loose-file override folder. Game
assets are packed into archives, and a mod is a set of replacement payloads
for named resources plus the bundles those resources belong to. A mod only
takes effect once it is merged into a patch layer the game loads.

Sources: the layouts below were learned from Frosty Tool Suite's source (read
as a reference only; it is CC BY-NC-ND, so no code was ported) and checked
against real mods and an installed game at patch 12. Anything marked
*unverified* was not exercised by a real file.

## Shared concepts

### Resource kinds

| Kind | Identified by | What it is |
|---|---|---|
| ebx | path, e.g. `da3/designcontent/cmp_chamberslots` | Game data objects (stats, plots, logic) |
| res | path | Compiled resources such as meshes and texture headers |
| chunk | GUID | Raw streamed data (mesh buffers, texture mips, audio) |
| bundle | path, e.g. `win32/da3/.../hero_bundle` | A group of ebx, res and chunks loaded together |

A resource can sit in several bundles. A mod that replaces a resource must
have it replaced in every bundle that contains it.

### Payloads

Payloads are stored exactly as the game's archives (`.cas`) store them, so
they can be copied into a new archive without recompression. A payload is a
sequence of blocks, each with an 8-byte **big-endian** header:

| Offset | Size | Field |
|---|---|---|
| 0 | 4 | uncompressed size of this block (at most 65536) |
| 4 | 2 | compression type; `0x0270` = zlib |
| 6 | 2 | compressed size of this block |
| 8 | n | compressed data |

Every payload in the sample mods used `0x0270`. Other compression types exist
in Frostbite but were not seen in Inquisition mods (*unverified*).

The SHA-1 a mod records for a resource is the hash of the stored (compressed)
payload, not of the decompressed data.

### Bundle name hash

Bundles are often referenced by a 32-bit hash of their lowercase name:

```
hash = 5381
for each byte: hash = (hash * 33) XOR byte      (32-bit wraparound)
```

It is stored as a signed 32-bit integer (`fnv1()` in `binary.py`).

### Strings and numbers

Unless stated otherwise, integers are little-endian and strings are
NUL-terminated with one byte per character.

## `.daimod` (DAI Mod Manager)

The older format. One file holds everything.

| Field | Type | Notes |
|---|---|---|
| magic | 8 bytes | `DAIMODV2` |
| unknown | int32 | 1 in every sample |
| name | string | internal name, often `NewMod` |
| manifest | string | XML, described below |
| script | string | C# source, empty for ordinary mods |
| payload count | int32 | |
| payloads | repeated | int32 size, then that many bytes |

### Manifest

```xml
<daimod version="1" id="GUID" minPatchVersion="8" toolSet="131">
  <details>
    <name/> <version/> <author/> <description/>
  </details>
  <requirements/>
  <resources>
    <resource name="da3/.../hero_mesh" type="res" action="modify"
              resType="1236358868" resRid="8554772854977652563"
              meta="A01D0000..." originalSize="7932" size="2031"
              originalSha1="..." sha1="..." resourceId="0" />
    <resource name="F6ABF44CDA595DA89209DAFF20423A71" type="chunk"
              action="remove" originalSha1="..." />
    <resource name="F420B7DF4132194E8D902504CF0B098A" type="chunk"
              action="add" chunkH32="495059441" meta="00"
              rangeStart="0" rangeEnd="0" logicalOffset="0"
              logicalSize="176032" size="98253" sha1="..." resourceId="2" />
  </resources>
  <bundles>
    <bundle name="win32/da3/.../hero_bundle" action="modify">
      <entries> <entry id="0"/> <entry id="2"/> </entries>
    </bundle>
  </bundles>
</daimod>
```

Resource attributes:

| Attribute | Applies to | Meaning |
|---|---|---|
| `type` | all | `ebx`, `res` or `chunk` |
| `action` | all | `add`, `modify` or `remove` |
| `name` | all | path for ebx/res; for chunks the hex of the GUID's 16 on-disk bytes |
| `resourceId` | add, modify | index into the payload list; absent for `remove` |
| `sha1` | add, modify | SHA-1 of the stored payload |
| `originalSha1` | modify, remove | SHA-1 of the payload being replaced |
| `originalSize` | ebx, res | uncompressed size |
| `size` | add, modify | stored size |
| `resType`, `resRid`, `meta` | res | resource type id, resource id, metadata as hex |
| `chunkH32`, `rangeStart`, `rangeEnd`, `logicalOffset`, `logicalSize` | chunk | chunk metadata; `logicalSize` is the uncompressed size |
| `meta` | chunk | `00` when unused; otherwise hex, with the first mip at hex digits 20-27 (*unverified*, taken from Frosty) |

Points that are easy to get wrong:

- A bundle's `<entry id>` is the position of the resource **in the manifest**,
  counting `remove` entries too. It is not the `resourceId`.
- The chunk `name` is the raw GUID bytes, so the first three GUID fields are
  byte-swapped relative to the usual text form.
- Frosty drops `remove` entries when it imports a daimod. Our reader keeps
  them.

### Configurable mods

When `script` is not empty the mod is "configurable": the script draws a
settings dialog and then rewrites or disables the mod's own payloads. Such a
mod cannot be applied without running C#. The reader exposes the script text
(`PatchMod.script`) so these mods can be detected.

## `.fbmod` (Frosty Mod Manager)

Two layouts share the extension. They are told apart by the first 8 bytes.

### Binary layout (current)

| Field | Type | Notes |
|---|---|---|
| magic | 8 bytes | `FROSTY` `00` `01` |
| version | uint32 | 1 to 5 |
| payload table offset | int64 | |
| payload count | int32 | |
| game profile | byte length + string | `DragonAgeInquisition` |
| game version | int32 | the `head` value of the game's `layout.toc` when the mod was made |
| title, author, category, version, description | strings | |
| link | string | version 5 and later only |
| resource count | int32 | |
| resources | repeated | see below |
| payload table | at its offset | per payload: int64 offset, int64 size |
| payload data | after the table | offsets are relative to the end of the table |

Each resource record starts with a one-byte kind: 0 embedded, 1 ebx, 2 res,
3 chunk, 4 bundle. Then, in this order:

| Field | Type | Present when |
|---|---|---|
| payload index | int32 | always; -1 means no payload |
| name | string | version 4+, or when it has a payload |
| SHA-1 | 20 bytes | has a payload |
| original size | int64 | has a payload |
| flags | byte | has a payload |
| handler hash | int32 | has a payload |
| user data | string | has a payload, version 3+ |
| existing bundles | int32 count + int32 hashes | has a payload, version 3 and earlier; ignored |
| bundles to add to | int32 count + int32 hashes | version 4+, or when it has a payload |

Flags: `0x01` store inline in the bundle, `0x02` chunk listed in the
superbundle index instead of a bundle, `0x08` resource is new to the game.

Kind-specific fields follow:

| Kind | Fields |
|---|---|
| res | uint32 type, uint64 resource id, int32 metadata length, metadata |
| chunk | uint32 range start, uint32 range end, uint32 logical offset, uint32 logical size, int32 h32, int32 first mip |
| bundle | string name (replaces the base name), int32 superbundle hash |
| ebx, embedded | none |

The first five records are embedded images: the icon and four screenshot
slots. They are not game resources.

Since version 4 a record lists only the bundles a resource is **added** to.
The bundles it already lives in are not stored; the merge has to look them up
in an index of the game's own data.

A non-zero handler hash means the payload is not a plain replacement but
input for a type-specific merge, so that several mods can change the same
resource. The hash is the FNV-1 hash of the handler's name. The only handler
that applies to this game is the one for text mods, see
[Text mods](#text-mods); an entry with any other handler is skipped with a
warning.

### Legacy layout

Older Frosty versions wrote a single tagged object (the same encoding as the
game's `.toc` files, see below) and kept payloads in separate files named
`<mod name>_01.archive`, `_02.archive`, and so on, beside the `.fbmod`.
Frosty also converts a `.daimod` into this layout on import.

Top-level fields: `magic` (`FBMODV1` to `FBMODV3`), `gameProfile`,
`gameVersion`, `title`, `author`, `category`, `version`, `description`,
`screenshots`, `resources`, `actions`.

Each entry of `resources` has `name`, `type` (`ebx`, `res`, `chunk`, `bundle`,
`superbundle`), `sha1`, `compressedSize`, `uncompressedSize`, `archiveIndex`,
`archiveOffset`, `shouldInline`, and the same res and chunk metadata as above
(`resType`, `resRid`, `resMeta`, `rangeStart`, `rangeEnd`, `logicalOffset`,
`logicalSize`, `h32`, `firstMip`).

Each entry of `actions` has `resourceId` (index into `resources`), `type`
(`add`, `modify`, `remove`) and `bundle` (a bundle name; the special name
`chunks` means the superbundle's chunk list).

This layout is covered only by a synthetic self-test (*unverified* against a
real file).

## Text mods

The game's lines are in text tables: `res` entries of type
`LocalizedStringResource` (`0x5E862E05`), one per language and level, in the
`win32/loctext/<language>` superbundles. A text mod made with Frosty's BioWare
localization plugin does not replace a table. Its `res` record has the handler
hash of `localizedstringresource`, and its payload holds only the lines the
mod changes. The merge reads the game's table, applies the lines of all mods
in list order (the later mod wins a line two of them change) and stores the
rebuilt table as an ordinary replaced `res`.

### Payload of a text mod

The payload is not block-compressed.

| Field | Type | Notes |
|---|---|---|
| type name | NUL-terminated | .NET type name, contains `ModifiedLocalizationResource` |
| version | uint32 | 1, or 2 when adjectives follow |
| table id | uint64 | `resRid` of the table the mod was made against |
| line count | int32 | |
| lines | uint32 id + string | repeated |
| adjective count | int32 | version 2 only |
| adjectives | uint32 id + int32 count + strings | version 2 only; one string per declension |

A string is its UTF-8 byte length as a varint (7 bits per byte, low group
first) followed by the bytes.

### Text table

All values are little-endian.

| Part | Content |
|---|---|
| header | 10 x uint32: magic `0xD78B40EB`, unknown, data offset, 2 x unknown, length of the longest text in UTF-8 bytes, node count, node offset, string count, string offset |
| block list | (uint32 count, uint32 offset) pairs up to the node offset: two blocks of 8-byte records of unknown use, then one block per declension |
| nodes | uint32 each, in pairs: the two branches of a tree node |
| strings | (uint32 id, int32 bit position) |
| blocks | the two unknown blocks, then (id, bit position) rows per declension |
| data | the coded texts |

- **Tree.** A node value below the pair count is the number of another pair.
  Any other value is the bitwise complement of a UTF-16 unit. The last pair
  is the root, and a pair only refers to pairs before it.
- **Texts.** A text is a run of codes ending with the code of unit 0. Bits
  are numbered from the low bit of each byte, and a position counts bits from
  the data offset. Equal texts are stored once and share a position. The data
  is padded to a multiple of four bytes.
- **Ids.** The top three bits of an id are flags. The string rows and the
  declension rows are sorted by the low 29 bits, a flagged id after its plain
  twin.
- **Declensions.** Languages that decline adjectives in crafted item names
  have one block per form; all blocks list the same ids. The second unknown
  block has one record per declension block.
- **Res meta.** Its first four bytes repeat the data offset, and the game
  reads the offset from there.

Reading every table of the game (279 of them, all in superbundles with a
catalogue) and writing it back gives the same bytes. When a changed line
needs a character the table's tree does not have, a new tree is built from
the texts.

## Tagged object format

Used by `.toc`, `.sb`, `layout.toc` and legacy `.fbmod`. A value is a tree of
named fields. Each entry is:

1. a type byte: low 5 bits are the type, bit `0x80` set means "no name";
2. the name as a NUL-terminated string, unless that bit is set;
3. the value.

| Type | Value | Encoding |
|---|---|---|
| 1 | list | varint byte size, entries, `00` terminator (counted in the size) |
| 2 | object | same as list, entries are named |
| 6 | bool | 1 byte |
| 7 | string | varint length, bytes including a trailing NUL |
| 8 | int32 | 4 bytes |
| 9 | int64 | 8 bytes |
| 11 | float | 4 bytes |
| 12 | double | 8 bytes |
| 15 | GUID | 16 bytes |
| 16 | SHA-1 | 20 bytes |
| 19 | byte array | varint length, bytes |

Varints are 7 bits per byte, least significant group first, high bit set on
every byte but the last.

The game's own `.toc` files put a 556-byte (`0x22C`) header in front of the
object, starting with `00 D1 CE 03` in Inquisition. With `00 D1 CE 01` the
body is additionally XOR-obfuscated with a key stored in the header; all 258
index files of a patch 12 install use the plain `03` form.

## How the game loads a merged patch

The official patch is `Update/Patch/`, whose `package.mft` reads:

```
Name patch
Authoritative
Version 12
```

DAI Mod Manager writes its merged output to a sibling folder
(`Update/Patch_ModManagerMerge/`) with a higher `Version`, and the game loads
that one. No launch argument is needed and no game file is changed.

This handler does the same. On deploy it reads the `.fbmod` and `.daimod`
files of the enabled mods straight from staging (they are never placed in the
game folder), merges them in mod-list order with the higher mod winning, and
writes `Update/Patch_Amethyst/` with the official version plus one. Restore
deletes that folder. Files the merge does not change are hard links to the
official patch.

### Chunks the base game lists

Some chunks are not held by a bundle but listed by a superbundle's own index:
the three most detailed levels of a mesh, and every texture chunk as a whole.
A patch cannot replace such a chunk under its own id. The game keeps reading
the base game's copy, so a replaced mesh is drawn with the old vertices
(stray triangles) and a replaced texture shows the old picture at the highest
texture quality. The official patch never re-lists a base chunk either: of the
1,932 chunks its `chunks0.toc` lists, none has an id the base game lists.

A `.daimod` already works that way, removing the old chunk and adding one
with a new id. A `.fbmod` keeps the id, so the merge gives each such chunk a
new one, derived from the old id and the payload's hash, and rewrites the id
inside the mesh or texture header that names it. Sound has no such header: its
chunk has an h32 of 0 and is named by the ebx object of the sound, which is
rewritten instead. The new chunk is listed in `chunks0` as an addition, and
bundles holding the old chunk hold the new one in its place. A chunk that
nothing in the mods names keeps its id, with a warning.

## Binary superbundles

Most of the game's superbundles are catalogue-backed: a bundle is a tagged
object naming payloads that live in the `cas_NN.cas` archives. The DLC and
multiplayer levels are stored the other way (no `cas` flag in the `.toc`): the
`.sb` file is bundles laid end to end, each carrying its own payloads. The
code is in `src/Utils/frostbite/bundle.py`.

### Bundle

Everything in the header is big-endian.

| Field | Size | Notes |
|---|---|---|
| header length | 4 | bytes that follow, up to the first payload; with this field it ends on a 16-byte boundary |
| magic | 4 | `9D798ED5` |
| member count | 4 | ebx + res + chunks |
| ebx, res, chunk counts | 3 × 4 | |
| strings offset | 4 | from the magic |
| chunk meta offset, size | 2 × 4 | from the magic; both 0 without chunks |
| SHA-1 | 20 each | one per member, in table order |
| ebx table | 8 each | name offset into the strings, unpacked size |
| res table | 8 each | as for ebx |
| res types | 4 each | |
| res meta | 16 each | |
| res ids | 8 each | |
| chunk table | 24 each | GUID, logical offset, logical size. The GUID's 16 bytes are in the order of its text form, unlike the little-endian layout the tagged format uses |
| chunk meta | | the tagged list `chunkMeta`, one `{h32, meta}` per chunk, but not in the chunk table's order: an entry belongs to the texture or mesh its `h32` names |
| strings | | NUL-terminated names |

The payloads follow in table order, each a run of the blocks described under
*Payloads*. A member's SHA-1 covers those stored blocks. A chunk stores
`(logical offset & 0xFFFF) | logical size` unpacked bytes: for a texture that
is only the smaller mips, and the whole chunk is found through a chunk list.

### Delta bundle

In a patched superbundle the `.toc` marks each bundle `base` (unchanged, read
from the base game's file) or `delta` (stored in the patch's file as a change
to the base copy, or to nothing when the base game has no such bundle).

| Field | Size | Notes |
|---|---|---|
| | 8 | `00000001 00000000` |
| payload offset | 4 | of the payload instructions, counted from byte 16 |
| payload size | 4 | |
| header length | 4 | of the rebuilt bundle |
| header instructions | | up to the payload offset |
| payload instructions | | to the end |

Header instructions are a 32-bit word, top byte the kind and the rest a byte
count: `00` copies that many bytes of the base header, `40` skips them, `80`
takes them from the delta itself. They must walk the whole base header.

Payload instructions are a word with the kind in the top four bits and a
count in the rest, applied to the base bundle's blocks in order:

| Kind | Meaning |
|---|---|
| 0 | take *count* base blocks as they are |
| 1 | rebuild one base block: *count* times (offset, skip, block): copy up to *offset*, insert the block, skip *skip* bytes |
| 2 | rebuild one base block from *count* bytes of edits: new size minus one (2), then (offset 2, skip 1, add 1, bytes) |
| 3 | *count* blocks stored in the delta |
| 4 | skip *count* base blocks |

Base blocks left over when the instructions end are appended. Blocks in a
delta are plain or LZ4 (compression byte `09`), never zlib.

### What the merge writes

A changed bundle becomes a delta whose header is given whole, with unchanged
members taken from the base file by block count and replaced ones stored as
plain blocks. The patch's other deltas are copied as they are. A chunk listed
by a binary superbundle's `.toc` (`id`, `offset`, `size`) is appended to the
patch's `.sb` and listed with its new place.
