//! Page-only materialization for a model made of simple arrays. Never
//! publish the partial scene as a snapshot usable by measure or render.
use super::*;
use cad_kernel::expander::{grid_cells, instance_key};
use cad_kernel::InsertCellSe3;

pub(super) type Selection = FxHashMap<Handle, Vec<InsertCellSe3>>;

#[derive(Clone, Copy)]
pub(super) struct Request {
    instances: bool,
    offset: usize,
    limit: usize,
}

struct Grid<'a> {
    ins: &'a Insert,
    base: acadrust::Vector3,
    anchor: acadrust::Vector3,
    handle: String,
    count: usize,
}

fn grid<'a>(ctx: &BuildCtx<'_>, e: &'a EntityType) -> Option<Grid<'a>> {
    let ins = cad_kernel::as_insert(e)?;
    let br = cad_kernel::resolve_insert_block(ctx.doc, ins)?;
    let [id] = br.entity_handles.as_slice() else {
        return None;
    };
    let child = ctx.doc.get_entity(*id)?;
    if ins.normal != acadrust::Vector3::UNIT_Z
        || ins.block_name.is_empty()
        || ins.common.xdictionary_handle.is_some()
        || ins.common.invisible
        || child.common().invisible
        || !ctx.layers.is_visible(&ins.common.layer, None)
        || !ctx.layers.is_visible(
            &resolve_effective_layer(&child.common().layer, Some(&ins.common.layer)),
            None,
        )
    {
        return None;
    }
    let points = ctx.grid_points(ins, br)?;
    let (corners, clipped) =
        cad_kernel::expand_insert_corner_cells_se3(ins, br.base_point, None, MAX_MINSERT_DIM);
    if clipped
        || corners.iter().any(|cell| {
            !cell.mat4.0.iter().all(|v| v.is_finite())
                || points.iter().any(|&p| {
                    let q = cell.mat4.transform_point(p);
                    !crate::coord_is_valid(q.x) || !crate::coord_is_valid(q.y)
                })
        })
    {
        return None;
    }
    Some(Grid {
        ins,
        base: br.base_point,
        anchor: *points.first()?,
        handle: format!("{:X}", id.value()),
        count: grid_cells(ins, br.base_point)?.len(),
    })
}

struct Rank {
    anchor: (f64, f64),
    grid: usize,
    row: u16,
    col: u16,
}

pub(super) fn plan(
    ctx: &BuildCtx<'_>,
    ordered: &[&EntityType],
    req: Request,
) -> Result<Option<(Selection, usize)>, String> {
    let Some(grids) = ordered
        .iter()
        .map(|e| grid(ctx, e))
        .collect::<Option<Vec<_>>>()
    else {
        return Ok(None);
    };
    let mut selected = Selection::default();
    let mut total = 0usize;
    for g in &grids {
        if selected.insert(g.ins.common.handle, Vec::new()).is_some() {
            return Ok(None);
        }
        total = total
            .checked_add(g.count)
            .ok_or("ResourceLimitExceeded: grid count")?;
    }
    let start = req.offset.min(total);
    let end = start.saturating_add(req.limit).min(total);
    if total <= end - start {
        return Ok(None);
    }
    if req.instances {
        // Draw order, then row-major. Skip entire grids in constant time.
        let mut at = 0;
        for g in &grids {
            let from = start.saturating_sub(at).min(g.count);
            let to = end.saturating_sub(at).min(g.count);
            if to > from {
                let cells = grid_cells(g.ins, g.base).ok_or("Invalid grid")?;
                selected
                    .get_mut(&g.ins.common.handle)
                    .unwrap()
                    .extend(cells.skip(from).take(to - from));
            }
            at += g.count;
        }
    } else if start < end {
        // Spatial order crosses INSERT boundaries. Select just the requested
        // rank interval; the ordinary query sorter orders the surviving rows.
        let _lease = crate::memory_budget::reserve(
            "array query anchors",
            total.saturating_mul(std::mem::size_of::<Rank>()),
        )?;
        let mut ranks = Vec::with_capacity(total);
        for (grid, g) in grids.iter().enumerate() {
            crate::cache_version::check_cancelled()?;
            let cells = grid_cells(g.ins, g.base).ok_or("Invalid grid")?;
            ranks.extend(cells.map(|cell| {
                let world = Mat4::IDENTITY.mul(&cell.mat4);
                let p = g.anchor;
                Rank {
                    anchor: world.apply_xyz_xy(p.x, p.y, p.z),
                    grid,
                    row: cell.row,
                    col: cell.col,
                }
            }));
        }
        let cmp = |a: &Rank, b: &Rank| {
            let (ga, gb) = (&grids[a.grid], &grids[b.grid]);
            crate::protocol::anchor_order(
                (a.anchor.0, a.anchor.1, &ga.handle),
                (b.anchor.0, b.anchor.1, &gb.handle),
            )
            .then_with(|| {
                instance_key(ga.ins, a.row, a.col).cmp(&instance_key(gb.ins, b.row, b.col))
            })
        };
        if end < total {
            ranks.select_nth_unstable_by(end, cmp);
        }
        if start != 0 {
            ranks[..end].select_nth_unstable_by(start, cmp);
        }
        for r in &ranks[start..end] {
            let g = &grids[r.grid];
            selected
                .get_mut(&g.ins.common.handle)
                .unwrap()
                .push(InsertCellSe3::new(g.ins, g.base, None, r.row, r.col));
        }
    }
    crate::cad_trace!("query.array_page","instances"=>req.instances,"total"=>total,
        "offset"=>start,"materialized"=>end-start);
    Ok(Some((selected, total)))
}

/// Own the snapshot while the serializer borrows the selected rows.
pub struct QueryPage<'a> {
    pub(super) scene: Arc<NormalizedScene>,
    request: Request,
    total: Option<usize>,
    bbox: Option<[f64; 4]>,
    layers: &'a [String],
    types: &'a [String],
    block: Option<&'a str>,
    text: Option<(&'a str, bool)>,
}

impl<'a> QueryPage<'a> {
    #[allow(clippy::too_many_arguments)]
    pub fn load(
        file: &str,
        layout: &str,
        rotate: bool,
        bbox: Option<[f64; 4]>,
        layers: &'a [String],
        types: &'a [String],
        block: Option<&'a str>,
        text: Option<(&'a str, bool)>,
        instances: bool,
        offset: usize,
        limit: usize,
    ) -> Result<Self, String> {
        let request = Request {
            instances,
            offset,
            limit,
        };
        let can_page = bbox.is_none()
            && layers.is_empty()
            && types.is_empty()
            && block.is_none()
            && text.is_none()
            && (limit > 0 || offset == usize::MAX);
        let window = QueryWindow {
            instances,
            bounds: bbox
                .filter(|b| b.iter().all(|v| v.is_finite()))
                .map(normalize_bbox),
            page: can_page.then_some(request),
            total: Default::default(),
            pruned: Default::default(),
        };
        let scene = load_snapshot(
            file,
            layout,
            rotate,
            None,
            (can_page || window.bounds.is_some()).then_some(&window),
        )?;
        Ok(Self {
            scene,
            request,
            total: window.total.get(),
            bbox,
            layers,
            types,
            block,
            text,
        })
    }

    fn offset(&self) -> usize {
        if self.total.is_some() {
            0
        } else {
            self.request.offset
        }
    }

    fn cursor(&self, total: usize, returned: usize) -> Result<(usize, Option<usize>), String> {
        let start = self.request.offset.min(total);
        if returned != (total - start).min(self.request.limit) {
            return Err("IncompleteQuery: array page did not match planned cardinality".into());
        }
        let end = start + returned;
        Ok((start, (end < total).then_some(end)))
    }

    pub fn entities(
        &self,
        points: bool,
        occluded: bool,
    ) -> Result<QueryResult<QueryEntity<'_>>, String> {
        self.entity_rows(occluded, |index, entity| QueryEntity {
            entity,
            include_points: points,
            viewport_ref: source::viewport_ref(&self.scene, index),
        })
    }

    pub(super) fn entity_rows<'b, R>(
        &'b self,
        occluded: bool,
        project: impl Fn(usize, &'b SceneEntity) -> R,
    ) -> Result<QueryResult<R>, String> {
        if self.request.instances {
            return Err("InvalidArgs: expected entity query".into());
        }
        let mut page = entity_page(
            &self.scene,
            self.bbox,
            self.layers,
            self.types,
            self.block,
            self.text,
            occluded,
            self.offset(),
            self.request.limit,
            project,
        )?;
        if let Some(total) = self.total {
            (page.offset, page.next_offset) = self.cursor(total, page.returned)?;
            page.total = total;
            page.truncated = page.next_offset.is_some() || self.scene.truncated;
        }
        Ok(page)
    }

    pub fn instances(&self) -> Result<BlockInstancesResult<&BlockInstanceRow>, String> {
        self.instance_rows(std::convert::identity)
    }

    pub(super) fn instance_rows<'b, R>(
        &'b self,
        project: impl Fn(&'b BlockInstanceRow) -> R,
    ) -> Result<BlockInstancesResult<R>, String> {
        if !self.request.instances {
            return Err("InvalidArgs: expected instance query".into());
        }
        let mut page = block_instance_page(
            &self.scene,
            self.block,
            self.bbox,
            self.layers,
            self.offset(),
            self.request.limit,
            project,
        );
        if let Some(total) = self.total {
            (page.offset, page.next_offset) = self.cursor(total, page.returned)?;
            page.total = total;
            page.truncated = page.next_offset.is_some() || self.scene.truncated;
        }
        Ok(page)
    }
}
