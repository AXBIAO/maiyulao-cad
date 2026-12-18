//! Single-source-of-truth leaf entity geometry extraction layer (`entity_geom`).
//!
//! Eliminates parallel `match EntityType::*` decoding across `geometry_core`,
//! `scene_ir`, `rich_ir`, and `domains/*` so bounding boxes, cursor anchors,
//! query structures, and render primitives are mathematically conserved.

pub(crate) mod leader;
