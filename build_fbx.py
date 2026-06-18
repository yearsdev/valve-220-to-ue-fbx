#!/usr/bin/env python3
"""
Banishment - TrenchBroom Valve 220 .map to Unreal FBX exporter.

Converts a TrenchBroom Quake 1 .map file (Valve 220 format) into an FBX where
every worldspawn brush becomes its own mesh, each with its pivot baked to the
bottom-left corner, exactly one placeholder material slot, and geometry in
Unreal's coordinate space.

Run headless inside Blender:

    blender --background --python build_fbx.py -- <input.map> <output.fbx> [--scale 1.0] [--prefix SM_]

See Banishment_TrenchBroom_to_FBX_Exporter_Spec.md for the full design.
"""

import sys
import re
import itertools
from math import atan2

import bpy
from mathutils import Vector


# ---------------------------------------------------------------------------
# Defaults / constants (all tunable here, per spec section 4)
# ---------------------------------------------------------------------------
SCALE                  = 1.0          # Quake unit -> UE unit (1 = 1 cm). 2.54 for inch-accurate.
ASSET_PREFIX           = "SM_"
MATERIAL_NAME          = "MAT_Placeholder"
EPS_ON_PLANE           = 0.01         # vertex-on-plane and inside-halfspace tolerance
EPS_DEDUPE             = 0.01         # merge coincident vertices
EPS_DENOM              = 1e-6         # reject near-parallel plane triples
INCLUDE_ENTITY_CLASSES = {"worldspawn"}


# ---------------------------------------------------------------------------
# 1. Parser : .map file -> list of brushes (each a list of (p0, p1, p2) triples)
# ---------------------------------------------------------------------------

# A Valve 220 face line looks like:
#   ( x0 y0 z0 ) ( x1 y1 z1 ) ( x2 y2 z2 ) TEXNAME [ ux uy uz uoff ] [ vx vy vz voff ] rot sx sy
# We extract ONLY the parenthesized ( x y z ) coordinate triples. The first
# three define the face plane and are all we ever use.
_TRIPLE_RE = re.compile(r"\(\s*([-\d.eE]+)\s+([-\d.eE]+)\s+([-\d.eE]+)\s*\)")

# Key/value lines inside an entity look like:  "key" "value"
_KEYVAL_RE = re.compile(r'"([^"]*)"\s*"([^"]*)"')


def parse_map(path):
    """
    Parse a Valve 220 .map with a simple brace-depth state machine.

    Returns a list of brushes, where each brush is a list of faces and each
    face is a tuple of three mathutils.Vectors (p0, p1, p2) taken from the
    first three coordinate triples on the face line.

    Only brushes belonging to entities whose classname is in
    INCLUDE_ENTITY_CLASSES (default: worldspawn) are collected. Everything
    else (point entities, func_* brush entities, triggers, clip/skip) is
    ignored completely.
    """
    with open(path, "r") as fh:
        lines = fh.readlines()

    brushes = []

    depth = 0                 # brace nesting depth
    in_entity = False         # are we between the entity's outer braces?
    entity_classname = None   # classname collected from key/value lines
    entity_accepted = False   # does this entity's class qualify for inclusion?
    in_brush = False          # are we inside a nested brush block?
    current_brush = None      # list of faces being accumulated

    for raw in lines:
        line = raw.strip()

        # Tolerate TrenchBroom comment lines ("// entity N", "// brush N") and
        # blank lines. They never carry geometry or braces we care about.
        if not line or line.startswith("//"):
            continue

        if line.startswith("{"):
            depth += 1
            if depth == 1:
                # depth 0 -> 1 opens a new entity. Reset its state.
                in_entity = True
                entity_classname = None
                entity_accepted = False
            elif depth == 2 and in_entity:
                # A nested block inside an entity is a brush. We only bother
                # accumulating its faces if the entity qualified.
                in_brush = entity_accepted
                current_brush = [] if entity_accepted else None
            continue

        if line.startswith("}"):
            if depth == 2 and in_brush:
                # Closing a brush block.
                if current_brush:
                    brushes.append(current_brush)
                in_brush = False
                current_brush = None
            elif depth == 1:
                # Closing the entity block.
                in_entity = False
                entity_classname = None
                entity_accepted = False
            depth -= 1
            continue

        # Non-brace content line.
        if depth == 1 and in_entity:
            # Entity-level key/value line, e.g. "classname" "worldspawn".
            m = _KEYVAL_RE.match(line)
            if m:
                key, value = m.group(1), m.group(2)
                if key == "classname":
                    entity_classname = value
                    entity_accepted = value in INCLUDE_ENTITY_CLASSES
            continue

        if depth == 2 and in_brush and line.startswith("("):
            # A brush face line. Extract the first three coordinate triples and
            # DISCARD everything after them: the texture name, the two bracketed
            # texture axes, the rotation, and the two scale values. Those are
            # only meaningful for UVs, and UE uses world-aligned materials, so
            # they are intentionally thrown away. (Not a bug -- see spec 3.1.)
            triples = _TRIPLE_RE.findall(line)
            if len(triples) >= 3:
                p0 = Vector([float(c) for c in triples[0]])
                p1 = Vector([float(c) for c in triples[1]])
                p2 = Vector([float(c) for c in triples[2]])
                current_brush.append((p0, p1, p2))
            continue

    return brushes


# ---------------------------------------------------------------------------
# 2. Solver : brush (list of face point-triples) -> (verts, faces) in Quake space
# ---------------------------------------------------------------------------

def _plane_from_face(p0, p1, p2):
    """
    Step 1 - plane from a face's three points.

    n = normalize(cross(p0 - p1, p2 - p1)) is the OUTWARD normal, following the
    qbsp convention (points listed clockwise when viewed from outside the brush).
    d = dot(n, p0) so the plane equation is dot(n, x) = d.

    A point x is INSIDE this face's half-space when dot(n, x) <= d + EPS. The
    direction of this inequality is critical: with outward normals, the brush
    interior lies on the side where dot(n, x) is LESS than d. Flipping this sign
    is the single most common way a brush solver inverts and yields empty or
    unbounded results. Returns None for collinear (degenerate) points.
    """
    n = (p0 - p1).cross(p2 - p1)
    if n.length < EPS_DENOM:
        return None  # collinear points -> caller skips and logs the face
    n.normalize()
    d = n.dot(p0)
    return (n, d)


def solve_brush(faces_pts, brush_index):
    """
    Solve a brush (intersection of half-spaces) into (verts, faces) in Quake
    space. Returns None if the brush is degenerate (logged by caller).

    faces_pts: list of (p0, p1, p2) Vector triples.
    Returns: (verts, faces) where verts is a list of Vector and faces is a list
             of vertex-index lists, wound counter-clockwise as seen from outside.
    """
    # Step 1 - build a plane per face, dropping collinear faces.
    planes = []
    for fi, (p0, p1, p2) in enumerate(faces_pts):
        plane = _plane_from_face(p0, p1, p2)
        if plane is None:
            print(f"WARN: brush {brush_index} face {fi} collinear, skipped")
            continue
        planes.append(plane)

    if len(planes) < 4:
        return None

    # Step 2 - candidate vertices from every triple of face planes.
    candidates = []
    for i, j, k in itertools.combinations(range(len(planes)), 3):
        n_i, d_i = planes[i]
        n_j, d_j = planes[j]
        n_k, d_k = planes[k]

        # Cramer's rule for the intersection of three planes, in cross-product
        # form. denom is the scalar triple product; ~0 means the three planes
        # are parallel or share a line (no single intersection point).
        denom = n_i.dot(n_j.cross(n_k))
        if abs(denom) < EPS_DENOM:
            continue
        p = (d_i * n_j.cross(n_k)
             + d_j * n_k.cross(n_i)
             + d_k * n_i.cross(n_j)) / denom

        # Step 3 - keep p only if it lies inside (or on) EVERY face half-space.
        # Same outward-normal inequality as the plane definition above.
        if all(n_m.dot(p) <= d_m + EPS_ON_PLANE for (n_m, d_m) in planes):
            candidates.append(p)

    # Step 4 - deduplicate coincident points (corners are found by multiple
    # plane triples) into a unique vertex set.
    unique = []
    for p in candidates:
        for q in unique:
            if (p - q).length <= EPS_DEDUPE:
                break
        else:
            unique.append(p)

    if len(unique) < 4:
        return None

    # Step 5 - build a wound polygon ring for each face plane.
    faces = []
    for (n, d) in planes:
        ring = [vi for vi, v in enumerate(unique)
                if abs(n.dot(unique[vi]) - d) <= EPS_ON_PLANE]
        if len(ring) < 3:
            # A face that touches fewer than 3 verts is degenerate; skip it but
            # keep solving (the validity gate in caller catches bad brushes).
            print(f"WARN: brush {brush_index} face has <3 verts, skipped")
            continue

        center = Vector((0.0, 0.0, 0.0))
        for vi in ring:
            center += unique[vi]
        center /= len(ring)

        # Build an in-plane 2D basis (u, w) and sort the ring by angle so the
        # vertices wind counter-clockwise as seen from outside (looking along
        # +n). This yields an outward-facing polygon in Quake space.
        u = (unique[ring[0]] - center)
        if u.length < EPS_ON_PLANE:
            continue
        u.normalize()
        w = n.cross(u)
        w.normalize()
        ring.sort(key=lambda vi: atan2((unique[vi] - center).dot(w),
                                       (unique[vi] - center).dot(u)))
        faces.append(ring)

    if len(faces) < 4:
        return None

    return (unique, faces)


# ---------------------------------------------------------------------------
# 3. Coordinate convert (Quake -> Unreal) + pivot bake
# ---------------------------------------------------------------------------

def quake_to_ue(v):
    """
    Convert a single vertex from Quake (right-handed, Z-up) to Unreal
    (left-handed, Z-up):  v_ue = (x, -y, z) * SCALE.

    Negating Y swaps handedness. By itself that would leave every face
    inside-out, so face winding is ALSO reversed (see emit step below). The
    handedness flip and the winding flip are a MATCHED PAIR -- apply both or
    neither. Applying one alone yields either a mirrored map or inside-out
    faces.
    """
    return Vector((v.x * SCALE, -v.y * SCALE, v.z * SCALE))


def convert_and_bake(verts, faces):
    """
    Apply the Quake->UE convert to every vertex, reverse every face's winding
    (the matched partner to the Y negate), then bake a bottom-left pivot.

    Returns (verts_local, faces_reversed, mn) where:
      - verts_local are vertices recentred so the per-axis minimum corner is at
        local (0,0,0);
      - faces_reversed are the index lists with winding flipped;
      - mn is the world-space minimum corner, used as the object's location.
    """
    verts_ue = [quake_to_ue(v) for v in verts]

    # Reverse each face's index order. Combined with the Y negate in
    # quake_to_ue, the normal still points outward in UE space.
    faces_reversed = [list(reversed(f)) for f in faces]

    # Pivot bake (spec section 7). The Static Mesh asset pivot is defined purely
    # by where local (0,0,0) falls in the vertex data. We recentre to the
    # per-axis minimum corner (the bottom-left-near-floor corner), which puts
    # that corner at local (0,0,0) -- this is exactly what fixes the HammUEr
    # collapsed-pivot problem. Setting object.location = mn then restores the
    # real world position.
    mn = Vector((min(v.x for v in verts_ue),
                 min(v.y for v in verts_ue),
                 min(v.z for v in verts_ue)))
    verts_local = [v - mn for v in verts_ue]

    return (verts_local, faces_reversed, mn)


# ---------------------------------------------------------------------------
# 4. Blender mesh build + material + UV + FBX export
# ---------------------------------------------------------------------------

def reset_scene():
    """Start from an empty scene so only our brushes end up in the FBX."""
    bpy.ops.wm.read_factory_settings(use_empty=True)


def get_material():
    """Create the shared placeholder material once; reuse its datablock."""
    mat = bpy.data.materials.get(MATERIAL_NAME)
    if mat is None:
        mat = bpy.data.materials.new(name=MATERIAL_NAME)
    return mat


def build_object(name, verts_local, faces, location, material):
    """Build one mesh object: geometry, flat shading, material slot, UV layer."""
    mesh = bpy.data.meshes.new(name)
    mesh.from_pydata([tuple(v) for v in verts_local], [], faces)
    mesh.update()

    # Flat shading -- hard brush edges, no smoothing groups.
    for poly in mesh.polygons:
        poly.use_smooth = False

    # Exactly one material slot, assigned the shared placeholder.
    mesh.materials.append(material)

    # A trivial UV layer so the FBX is well-formed. Values are unused because
    # UE materials are world-aligned.
    mesh.uv_layers.new()

    obj = bpy.data.objects.new(name, mesh)
    obj.location = location  # places the baked bottom-left corner in the world
    bpy.context.scene.collection.objects.link(obj)
    return obj


def export_fbx(output_path):
    """Export all created mesh objects to FBX (spec section 8)."""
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
        axis_forward='X',     # starting point; confirm with the test brush
        axis_up='Z',
    )


# ---------------------------------------------------------------------------
# CLI / invocation
# ---------------------------------------------------------------------------

def parse_args(argv):
    """
    Parse args after the standalone '--' token:
        <input.map> <output.fbx> [--scale 1.0] [--prefix SM_]
    """
    if "--" in argv:
        argv = argv[argv.index("--") + 1:]
    else:
        argv = []

    positional = []
    scale = SCALE
    prefix = ASSET_PREFIX

    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--scale":
            scale = float(argv[i + 1]); i += 2
        elif a == "--prefix":
            prefix = argv[i + 1]; i += 2
        else:
            positional.append(a); i += 1

    if len(positional) < 2:
        sys.exit("ERROR: usage: blender --background --python build_fbx.py "
                 "-- <input.map> <output.fbx> [--scale 1.0] [--prefix SM_]")

    # Strip stray surrounding whitespace (e.g. a path mangled by a "\ "
    # line-continuation typo) so the file actually opens.
    return positional[0].strip(), positional[1].strip(), scale, prefix


def main():
    global SCALE, ASSET_PREFIX

    input_map, output_fbx, SCALE, ASSET_PREFIX = parse_args(sys.argv)

    map_basename = input_map.rsplit("/", 1)[-1].rsplit(".", 1)[0]

    brushes = parse_map(input_map)
    if not brushes:
        sys.exit("ERROR: no worldspawn brushes found (no worldspawn entity or "
                 "it has no brushes). Nothing to export.")

    reset_scene()
    material = get_material()

    built = 0
    skipped = []
    created_objs = []

    for index, faces_pts in enumerate(brushes):
        solved = solve_brush(faces_pts, index)
        if solved is None:
            print(f"WARN: brush {index} degenerate, skipped")
            skipped.append(index)
            continue

        verts, faces = solved

        # Validity gate (spec step 7): need >=4 unique verts AND >=4 faces.
        if len(verts) < 4 or len(faces) < 4:
            print(f"WARN: brush {index} degenerate, skipped")
            skipped.append(index)
            continue

        verts_local, faces_reversed, mn = convert_and_bake(verts, faces)

        name = f"{ASSET_PREFIX}{map_basename}_Brush_{index:04d}"
        obj = build_object(name, verts_local, faces_reversed, mn, material)
        created_objs.append(obj)
        built += 1

    if not created_objs:
        sys.exit("ERROR: every brush was skipped; nothing to export.")

    # Select only our meshes, then export.
    bpy.ops.object.select_all(action='DESELECT')
    for obj in created_objs:
        obj.select_set(True)
    bpy.context.view_layer.objects.active = created_objs[0]

    export_fbx(output_fbx)

    # Console summary.
    print("-" * 40)
    print(f"brushes parsed:   {len(brushes)}")
    print(f"meshes built:     {built}")
    if skipped:
        print(f"brushes skipped:  {len(skipped)}   {skipped}")
    else:
        print(f"brushes skipped:  0")
    print(f"output:           {output_fbx}")
    print("-" * 40)


if __name__ == "__main__":
    main()
