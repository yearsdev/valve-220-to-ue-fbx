# valve-220-to-ue-fbx

Convert a TrenchBroom **Quake 1 `.map` (Valve 220 format)** into an **FBX** for
Unreal Engine where **every worldspawn brush becomes its own mesh**, each with:

- its pivot baked to the **bottom-left corner** (min X, min Y, min Z),
- exactly **one placeholder material slot** (shared across all brushes),
- geometry in **Unreal's coordinate space** (not mirrored, not inside-out).

It's a single Python file run inside Blender's bundled Python. No add-ons.

This replaces the HammUEr workflow, which collapses the map to a single shared
origin (broken per-brush pivots) and a single material slot set. Here each brush
arrives as a separate Static Mesh asset/actor, and you texture everything in
Unreal with world-aligned materials, assigning a material per actor via the
Element 0 override in the Details panel.

## Requirements

- **Blender 4.x** (tested on 4.5 LTS). Provides `bpy` + `mathutils`.
- A Valve 220 `.map` exported from TrenchBroom (`"mapversion" "220"`).

## Usage

```sh
blender --background --python build_fbx.py -- <input.map> <output.fbx> [--scale 0.01] [--prefix SM_]
```

macOS example (Blender installed as an app):

```sh
cd /path/to/valve-220-to-ue-fbx
/Applications/Blender.app/Contents/MacOS/Blender -b -P build_fbx.py -- \
  ~/Desktop/LowerBottom.map LowerBottom.fbx --scale 0.01
```

`-b` = `--background`, `-P` = `--python`. Keep the whole command on one line, or
end each line with a trailing `\` and nothing after it.

> Troubleshooting: a `\` followed by a *space* (instead of a newline) is read by
> the shell as an escaped space, which gets prepended to the next argument — you'll
> see `FileNotFoundError: ... ' /path/to.map'` (note the leading space in quotes).
> The script now `.strip()`s the input/output paths so this no longer breaks, but
> the real fix is to remove the stray space after `\`.

On completion it prints a summary:

```
brushes parsed:   148
meshes built:     148
brushes skipped:  0
```

## Scale

Blender exports in meters and Unreal reads in centimeters (×100), so:

```
UE_size_cm = quake_units × scale × 100
```

- `--scale 0.01`   → 1 Quake unit = **1 cm**
- `--scale 0.0254` → 1 Quake unit = **2.54 cm** (true Quake scale, 1 unit = 1 inch)

Tip: bake the file at `--scale 0.01` and use Unreal's **Import Uniform Scale** as
a live knob (e.g. `2.54`) while dialing things in, then bake the final value once
you're happy. To match a known dimension: `scale = target_cm / quake_units / 100`.

## Unreal Engine import (important)

A Static Mesh asset has **no world position** — only an *actor* does. If you drag
the FBX into the Content Browser it imports as **content** and bakes world
coordinates into the vertices, collapsing every pivot to the origin (the very
problem this tool exists to avoid).

Instead, **File → Import Into Level…** (a *scene* import). Each brush then becomes
its own actor placed at its real position, referencing an asset that keeps the
bottom-left pivot. Choose **Create Level Actors** (one actor per mesh, not a single
Blueprint) so you can click and texture each brush individually.

Recommended settings:

- **Combine Meshes** → OFF (one asset + one pivot per brush)
- **Material Import Method** → Do Not Create Material (slot stays empty; assign in UE)
- **Import Uniform Scale** → your scale multiplier (see above)

> Note: UE 5.6 defaults to the Interchange importer. Importing *into the level*
> (scene import) preserves the per-node transforms and pivots; importing as
> *content* does not.

### Per-actor material workflow

Select an actor → Details → Materials → Element 0 → assign. The override lives on
the Static Mesh Component, so all brushes share one asset-level slot yet can be
painted individually across the map.

## How it works

1. **Parse** — brace-depth state machine reads worldspawn brushes only. Only the
   first three points of each Valve 220 face line are used (they define the plane);
   texture name, UV axes, rotation, and scale are intentionally discarded.
2. **Solve** — each brush is the intersection of its face half-spaces. Vertices are
   three-plane intersections (Cramer's rule) that lie inside every other plane,
   deduplicated and wound counter-clockwise per face.
3. **Convert + bake** — Quake (right-handed, Z-up) → Unreal (left-handed, Z-up) via
   `(x, -y, z)` plus a winding reversal (a matched pair). Each brush is recentered
   so its bottom-left corner is local (0,0,0) and the object is translated to its
   world position.
4. **Export** — one mesh per brush, flat shaded, one shared placeholder material, a
   trivial UV layer, written to FBX.

See [`Banishment_TrenchBroom_to_FBX_Exporter_Spec.md`](Banishment_TrenchBroom_to_FBX_Exporter_Spec.md)
for the full design spec.

## Scope / non-goals

- Worldspawn brushes only. Point entities, `func_*` brush entities, triggers, and
  clip/skip volumes are ignored. (Tunable via `INCLUDE_ENTITY_CLASSES` in the script.)
- No texture/UV authoring — materials are world-aligned and assigned in UE.
- No collision authoring — let UE generate simple collision on import if wanted.
- Not a live round-trip; `.map` brushes have no stable IDs across edits. This is a
  periodic bake of a locked blockout.
