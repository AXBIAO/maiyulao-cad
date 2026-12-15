//! Native operations never write flattened geometry back to the document.
use super::schema::Point;
use crate::expander::{as_insert_mut, resolve_insert_block};
use acadrust::{CadDocument, Handle, Vector3};
use serde::Deserialize;
use serde_json::{json, Value};
use std::collections::HashSet;

#[derive(Deserialize)]
#[serde(tag = "op", rename_all = "snake_case", deny_unknown_fields)]
pub(super) enum Operation {
    MoveInsert {
        handle_hex: String,
        block: String,
        delta: Point,
    },
}

pub(super) struct Move {
    handle: Handle,
    from: Vector3,
    to: Vector3,
}

impl Move {
    pub(super) fn resolve(
        doc: &CadDocument,
        operation: Operation,
        seen: &mut HashSet<Handle>,
    ) -> Result<Self, String> {
        let Operation::MoveInsert {
            handle_hex,
            block,
            delta: [dx, dy],
        } = operation;
        if handle_hex.is_empty()
            || handle_hex.len() > 16
            || !handle_hex.bytes().all(|c| c.is_ascii_hexdigit())
        {
            return Err("invalid hexadecimal handle".into());
        }
        let h = Handle::new(u64::from_str_radix(&handle_hex, 16).map_err(|_| "invalid handle")?);
        if h.is_null() || !seen.insert(h) {
            return Err("null or repeated handle".into());
        }
        let entity = doc.get_entity(h).ok_or("unknown entity")?;
        let ins = cad_kernel::as_insert(entity).ok_or("expected INSERT")?;
        let owner = doc
            .block_records
            .get("*Model_Space")
            .ok_or("missing Model")?;
        if ins.common.owner_handle != owner.handle || ins.block_name != block {
            return Err("expected a top-level Model INSERT with the exact raw block name".into());
        }
        let br = resolve_insert_block(doc, ins).ok_or("missing block definition")?;
        if br.is_anonymous()
            || crate::fidelity_ext::is_xref_block(br)
            || doc.is_dynamic_block(br.handle)
            || ins.is_minsert()
            || ins.has_attributes()
            || ins.normal != Vector3::UNIT_Z
            || ins.common.xdictionary_handle.is_some()
            || !ins.common.reactors.is_empty()
            || doc
                .layers
                .get(&ins.common.layer)
                .is_none_or(|l| l.is_locked())
        {
            return Err("unsupported linked, array, attributed, non-XY or locked INSERT".into());
        }
        let from = ins.insert_point;
        let to = Vector3::new(from.x + dx, from.y + dy, from.z);
        if !to.x.is_finite()
            || !to.y.is_finite()
            || !to.z.is_finite()
            || (dx == 0. && dy == 0.)
            || (dx != 0. && from.x == to.x)
            || (dy != 0. && from.y == to.y)
        {
            return Err("delta must be finite, representable and nonzero".into());
        }
        Ok(Self {
            handle: h,
            from,
            to,
        })
    }

    pub(super) fn apply(&self, doc: &mut CadDocument) -> Result<Value, String> {
        let ins = doc
            .get_entity_mut(self.handle)
            .and_then(as_insert_mut)
            .ok_or("lost INSERT during transaction")?;
        ins.insert_point = self.to;
        Ok(
            json!({"op":"move_insert","handle_hex":format!("{:X}",self.handle.value()),
            "block":ins.block_name,"from":[self.from.x,self.from.y],"to":[self.to.x,self.to.y]}),
        )
    }

    pub(super) fn verify(&self, doc: &CadDocument) -> Result<(), String> {
        let p = doc
            .get_entity(self.handle)
            .and_then(cad_kernel::as_insert)
            .ok_or("missing moved INSERT")?
            .insert_point;
        if (self.from.x != self.to.x && p.x == self.from.x)
            || (self.from.y != self.to.y && p.y == self.from.y)
        {
            return Err("LOSSY_WRITE_REFUSED: move lost at output precision".into());
        }
        Ok(())
    }
}
