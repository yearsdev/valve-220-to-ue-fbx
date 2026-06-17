# Banishment - TrenchBroom Valve 220 .map to Unreal FBX Exporter

Implementation specification for Claude Code.

Status: ready to build. Single-file Python tool, run inside Blender headless.

--------------------------------------------------------------------------------

## 1. Purpose

Convert a TrenchBroom Quake 1 `.map` file (Valve 220 format) into an FBX where
every worldspawn brush becomes its own mesh, each with:

- its pivot baked to the bottom-left corner (min X, min Y, min Z of the mesh),
- exactly one material slot (a shared placeholder),
- geometry in Unreal's coordinate space (not inside-out, not mirrored).

On import into UE 5.6 with Combine Meshes OFF, each brush arrives as a separate
Static Mesh asset and actor. The developer textures everything in Unreal using
world-aligned materials, then assigns a material per actor by overriding
Material Element 0 in the Details panel.

This replaces the HammUEr workflow, which collapses the map to a single shared
origin (broken per-brush pivots) and a single material slot set.

--------------------------------------------------------------------------------

## 2. Scope and non-goals

In scope:
- Parse Valve 220 brush geometry from the worldspawn entity only.
- Solve brush planes into mesh polygons.
- Bake per-brush bottom-left pivot.
- One placeholder material per mesh.
- Export FBX via Blender headless.

Non-goals (do not implement):
- No texture or UV authoring. Materials are assigned in UE. A trivial UV layer
  is emitted only so the FBX is well-formed.
- No entities of any kind become meshes. Worldspawn brushes only. Point entities,
  brush entities (func_*), triggers, and clip/skip volumes are ignored.
- No collision authoring (UE can generate simple collision on import if wanted).
- No live round-trip. Standard `.map` brushes have no stable IDs across edits, so
  this is a periodic bake of a locked blockout, not a sync tool.

--------------------------------------------------------------------------------

## 3. Input contract

### 3.1 Format

Valve 220. Confirmed by `"mapversion" "220"` in the header and by face lines that
carry explicit texture axis brackets. A face line looks like:

```
( x0 y0 z0 ) ( x1 y1 z1 ) ( x2 y2 z2 ) TEXNAME [ ux uy uz uoff ] [ vx vy vz voff ] rot sx sy
```

Only the first three parenthesized triples matter. They define the face plane.
Everything after the third triple (texture name, the two bracketed axes, rotation,
scale) is intentionally discarded, because materials are world-aligned in UE and
UVs are irrelevant. COMMENT this discard clearly so it is not mistaken for a bug.

### 3.2 Structure to parse

The file is a list of top-level `{ ... }` blocks (entities). Inside an entity,
key/value lines look like `"key" "value"`, and brushes are nested `{ ... }` blocks
whose lines start with `(`.

Parse rule:
- Collect brushes only from entities whose `classname` is in `INCLUDE_ENTITY_CLASSES`.
- Default `INCLUDE_ENTITY_CLASSES = {"worldspawn"}`.
- Ignore every other entity completely.

(The single config set leaves room to later include brush-entity classnames such
as func_detail if ever needed, without code changes. Default honors worldspawn-only.)

### 3.3 Parsing approach

A simple brace-depth state machine is sufficient:
- depth 0 -> 1 opens an entity; read its keys until the first nested `{`.
- inside an accepted entity, each nested `{ ... }` is a brush; collect its face lines.
- a face line is parsed by extracting the first three `( x y z )` triples via regex,
  e.g. `\(\s*([-\d.eE]+)\s+([-\d.eE]+)\s+([-\d.eE]+)\s*\)`, taking the first three
  matches as floats.

--------------------------------------------------------------------------------

## 4. Output contract

- One FBX containing one mesh object per worldspawn brush.
- Object name: `f"{ASSET_PREFIX}{map_basename}_Brush_{index:04d}"`
  (zero-padded, index is the worldspawn brush order). This becomes the UE asset name.
- Each mesh has exactly one material slot, assigned `MATERIAL_NAME`.
- Flat shading (hard edges). No smoothing groups.
- A trivial UV layer present on every mesh (values irrelevant).
- Each mesh's local origin (0,0,0) is its bottom-left corner; the object's
  location places that corner at its real world position.

Defaults / constants (all tunable at top of file):
```
SCALE                 = 1.0          # Quake unit -> UE unit (1 = 1 cm). 2.54 for inch-accurate.
ASSET_PREFIX          = "SM_"
MATERIAL_NAME         = "MAT_Placeholder"
EPS_ON_PLANE          = 0.01         # vertex-on-plane and inside-halfspace tolerance
EPS_DEDUPE            = 0.01         # merge coincident vertices
EPS_DENOM             = 1e-6         # reject near-parallel plane triples
INCLUDE_ENTITY_CLASSES = {"worldspawn"}
```

--------------------------------------------------------------------------------

## 5. Coordinate convention (Quake -> Unreal)

Quake/TrenchBroom is right-handed, Z-up. Unreal is left-handed, Z-up.

Conversion, applied per vertex:
```
v_ue = ( v.x * SCALE, -v.y * SCALE, v.z * SCALE )
```
Negating Y swaps handedness. On its own a mirror would leave faces inside-out, so
every face's winding is also REVERSED. The handedness flip in the coordinates and
the winding flip cancel, so UE renders the same world that was built in TrenchBroom.

COMMENT this pairing explicitly: negate Y AND reverse winding are a matched set.
Applying one without the other produces either a mirrored map or inside-out faces.

Leftover uniform scale and any whole-map rotation are acceptable and are corrected
in UE after import. The only orientation error that must not ship is a mirror,
which is what the test-brush step in section 11 guards against.

--------------------------------------------------------------------------------

## 6. Per-brush geometry algorithm (pure Python, mathutils.Vector)

A brush is the intersection of half-spaces, one per face. Vertices are where three
face planes meet AND the point lies inside all the other planes.

### Step 1 - Plane from each face

For face points p0, p1, p2:
```
n = normalize( cross(p0 - p1, p2 - p1) )    # outward normal (qbsp convention)
d = dot(n, p0)                              # plane equation: dot(n, x) = d
```
If the cross product length is ~0 (collinear points), skip the face and log it.
Interior test for any point x against this face: `dot(n, x) <= d + EPS_ON_PLANE`.

COMMENT the outward-normal convention and the direction of the inequality. This
sign is the single most common place a brush solver inverts and produces empty or
unbounded results.

### Step 2 - Candidate vertices from plane triples

For every combination of three distinct faces (i, j, k):
```
denom = dot(n_i, cross(n_j, n_k))
if abs(denom) < EPS_DENOM: continue        # planes parallel or coincident
p = ( d_i * cross(n_j, n_k)
    + d_j * cross(n_k, n_i)
    + d_k * cross(n_i, n_j) ) / denom
```
COMMENT this as Cramer's rule for three planes in cross-product form.

### Step 3 - Cull candidates outside the brush

Keep p only if it satisfies the interior test for EVERY face m:
```
keep = all( dot(n_m, p) <= d_m + EPS_ON_PLANE  for m in faces )
```
Discard otherwise.

### Step 4 - Deduplicate

Merge kept points that are within EPS_DEDUPE of each other into single vertices.
Result: the unique vertex set of the brush.

### Step 5 - Build face polygons

For each face (n, d):
```
ring = [ v for v in unique_verts if abs(dot(n, v) - d) <= EPS_ON_PLANE ]
if len(ring) < 3: skip face (degenerate brush, log it)
center = average(ring)
u = normalize(ring[0] - center)
w = normalize(cross(n, u))
sort ring by angle = atan2( dot(v - center, w), dot(v - center, u) )
```
This orders the ring counter-clockwise as seen from outside (from +n), giving an
outward-facing polygon in Quake space.

### Step 6 - Apply coordinate convert

For each polygon: convert its vertices with the section 5 formula, and emit the
face index list in REVERSED order (compensating the Y mirror so the normal still
points outward in UE space).

### Step 7 - Validity gate

A brush must yield at least 4 unique vertices and at least 4 faces. If not, skip
the whole brush and log `WARN: brush <index> degenerate, skipped`.

```
                  PER-BRUSH SOLVE
  faces (p0,p1,p2 each)
        |
        v
  n = norm(cross(p0-p1, p2-p1)); d = dot(n,p0)       (step 1)
        |
        v
  for each triple (i,j,k) of faces:                  (step 2)
        denom = dot(ni, cross(nj,nk))
        denom ~ 0 ? --yes--> skip triple
            | no
            v
        p = (di*cross(nj,nk)+dj*cross(nk,ni)+dk*cross(ni,nj)) / denom
            |
            v
        inside ALL planes? dot(nm,p) <= dm+eps       (step 3)
            |               |
           no              yes
            |               v
         discard         keep p
                            |
                            v
                  dedupe verts (step 4)
                            |
                            v
                  group per face plane, wind ccw      (step 5)
                            |
                            v
                  negate Y + reverse winding          (step 6)
                            |
                            v
                  >=4 verts and >=4 faces ?            (step 7)
                       no --> skip brush, log
                       yes --> emit mesh
```

--------------------------------------------------------------------------------

## 7. Pivot bake (per brush, in UE space)

After section 6, the brush vertices are in UE space. Compute bounds:
```
mn = ( min over verts of x, min of y, min of z )
v_local = v_ue - mn          # for every vertex
object_location = mn         # placed back into the world
```
The bottom-left-near-floor corner now sits at local (0,0,0), which becomes the
Static Mesh asset pivot. Setting the object's location to `mn` restores the real
world position.

COMMENT that the asset pivot is defined purely by where local (0,0,0) falls in the
vertex data, which is why recentering to `mn` is what fixes the HammUEr pivot
problem, and that "bottom-left" is the per-axis minimum corner.

--------------------------------------------------------------------------------

## 8. Blender build and FBX export

Run inside Blender's bundled Python (bpy and mathutils are available because the
script is launched with `blender --background --python`). No third-party addon is
used; Blender's only job is to hold the mesh and write FBX.

Per brush:
- Build mesh with `mesh.from_pydata(verts_local, [], faces)` then `mesh.update()`.
  (`faces` are the reversed index lists from section 6.)
- Create the object, link to the scene collection, set `object.location = mn`.
- Mark every polygon `use_smooth = False` (flat shading, hard brush edges).
- Add one material slot assigned a single shared material named `MATERIAL_NAME`
  (create the material once, reuse the datablock for all brushes).
- Add a UV layer (`mesh.uv_layers.new()`); leave coordinates at default. Present
  only so the FBX is valid; values are unused because UE materials are world-aligned.

Export (after selecting all created mesh objects):
```
bpy.ops.export_scene.fbx(
    filepath=output_path,
    use_selection=True,
    object_types={'MESH'},
    use_mesh_modifiers=True,
    mesh_smooth_type='FACE',
    use_triangles=False,
    add_leaf_bones=False,
    bake_anim=False,
    apply_unit_scale=True,
    global_scale=1.0,
    apply_scale_options='FBX_SCALE_NONE',
    axis_forward='X',     # starting point; see section 11
    axis_up='Z',
)
```
Because the Quake->UE transform is baked into the vertex data, the axis settings
above are a near pass-through and are only a starting point. The test brush in
section 11 confirms whether they need adjusting.

--------------------------------------------------------------------------------

## 9. Unreal Engine 5.6 import settings

- Combine Meshes: OFF. This is the critical one. It keeps one Static Mesh asset
  and one pivot per brush, which is the entire point of the tool.
- Material Import Method: Do Not Create Material. The mesh keeps a single empty
  slot; no stray placeholder material asset is generated. Textures are assigned in
  UE per actor.
- Build Nanite: off to start (optional later).
- Generate Missing Collision: optional.
- Transform Vertex to Absolute and Force Front XAxis: leave at defaults to start;
  confirm placement and orientation on the test brush before batching.

Per-actor material workflow in UE: select the actor(s), Details panel, Materials,
Element 0, assign. This override lives on the Static Mesh Component, so all brushes
can share one asset-level slot yet be painted individually across the map.

--------------------------------------------------------------------------------

## 10. CLI / invocation

```
blender --background --python build_fbx.py -- <input.map> <output.fbx> [--scale 1.0] [--prefix SM_]
```
Arguments after the standalone `--` token belong to the script. Parse `sys.argv`
from the index after `--`. `map_basename` for asset naming is derived from the
input filename stem (e.g. LowerBottom).

Console summary on completion:
```
brushes parsed:   <n>
meshes built:     <n>
brushes skipped:  <n>   (with the index list if any)
```

--------------------------------------------------------------------------------

## 11. Validation procedure (test brush) - do this before batching

1. Choose one asymmetric brush, ideally a wedge or ramp so a mirror is visible.
   In the sample LowerBottom.map, brush 2 is a slanted solid and works well.
2. Export only that brush and import to UE with Combine Meshes OFF.
3. Check three things:
   a. PIVOT: grab the actor. The move/rotate gizmo should sit at the bottom-left
      corner, not the center and not far away. If it is centered or distant, the
      section 7 recenter is wrong.
   b. NORMALS: the solid should be visible from outside and you should not see
      through it. If it looks hollow or inside-out, the winding reversal in
      section 6 was not applied (or applied twice).
   c. MIRROR: the wedge should slope the same direction as in TrenchBroom. If it
      is mirrored, the Y negate is effectively doubled. Fix by changing ONE of the
      two flips, not both: either remove the explicit `-v.y` in section 5, or set
      `axis_forward='-X'` in the FBX export. Re-test the single brush.
4. When the single brush reads correct on all three, run the full map.

--------------------------------------------------------------------------------

## 12. Edge cases and logging

- Collinear face points -> skip the face, log.
- Near-parallel plane triple -> skip the triple (already handled by EPS_DENOM).
- Brush with < 4 verts or < 4 faces -> skip the brush, log its index.
- Worldspawn has no brushes, or file has no worldspawn entity -> exit with a clear
  error message.
- Keep the parser tolerant of comment lines (TrenchBroom writes `// brush N` and
  `// entity N`) and blank lines.

--------------------------------------------------------------------------------

## 13. Commenting requirements

Comment heavily at these four spots, since they are where future reading is hard:

1. The Valve 220 face parse: why only the first three points are read and why the
   texture name, bracketed axes, rotation, and scale are deliberately discarded.
2. The plane solve: the outward-normal convention, the interior-test inequality
   direction, and the Cramer's-rule intersection formula.
3. The handedness step: negate Y and reverse winding are a matched pair.
4. The pivot bake: local (0,0,0) is the asset pivot, recenter to min corner fixes
   the HammUEr pivot problem, object.location restores world placement.

Light comments elsewhere are fine; these four are mandatory.

--------------------------------------------------------------------------------

## 14. Build order suggestion

1. Parser: file -> list of brushes (each a list of (p0,p1,p2)). Print counts.
2. Solver: brush -> (verts, faces) in Quake space. Verify vert counts look sane
   on the sample (mostly 8 for boxes).
3. Coordinate convert + pivot bake.
4. Blender mesh build + material + UV + FBX export.
5. Run the section 11 test brush, lock orientation, then batch.

End of spec.
