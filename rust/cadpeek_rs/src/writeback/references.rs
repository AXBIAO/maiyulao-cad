//! A perfectly faithful serialization of an already dangling link is still
//! a bad edit. Check incoming links on the original, not just the readback.
use acadrust::objects::ObjectType;
use acadrust::xdata::{ExtendedData, XDataValue};
use acadrust::{CadDocument, EntityType, Handle};
use std::collections::HashSet;

pub(crate) fn check_references(
    doc: &CadDocument,
    deleted: &HashSet<Handle>,
    modified: &HashSet<Handle>,
) -> Result<(), String> {
    if modified.is_empty() {
        return Ok(());
    }
    let linked = |h: &Handle| deleted.contains(h);
    let xdata = |data: &ExtendedData| {
        data.records().iter().any(|r| {
            r.values
                .iter()
                .any(|v| matches!(v, XDataValue::Handle(h) if linked(h)))
        })
    };
    let reject = |owner: Handle, kind: &str| {
        Err(format!(
            "LOSSY_WRITE_REFUSED: {kind} reference from {owner} would be invalidated"
        ))
    };
    for entity in doc.entities() {
        let c = entity.common();
        if deleted.contains(&c.handle) {
            continue;
        }
        if let EntityType::Hatch(h) = entity {
            if h.paths
                .iter()
                .any(|p| p.boundary_handles.iter().any(|id| modified.contains(id)))
            {
                return reject(c.handle, "HATCH boundary");
            }
        }
        if deleted.is_empty() {
            continue;
        }
        if let EntityType::Leader(leader) = entity {
            if linked(&leader.annotation_handle) {
                return reject(c.handle, "LEADER annotation");
            }
        }
        if c.reactors.iter().any(linked) || xdata(&c.extended_data) {
            return reject(c.handle, "reactor or XDATA");
        }
        if let Some(ins) = cad_kernel::as_insert(entity) {
            for attr in &ins.attributes {
                if xdata(&attr.common.extended_data) || attr.common.reactors.iter().any(linked) {
                    return reject(attr.common.handle, "ATTRIB");
                }
            }
        }
    }
    if deleted.is_empty() {
        return Ok(());
    }
    for (id, obj) in crate::iter_object_entries_deterministic(doc) {
        let kind = match obj {
            ObjectType::XRecord(r)
                if !r.entries_complete
                    || r.entries
                        .iter()
                        .any(|v| v.value.as_handle().is_some_and(|h| linked(&h)))
                    || r.object_references.iter().any(|r| linked(&r.handle))
                    || r.reactors.iter().any(linked) =>
            {
                "XRECORD"
            }
            ObjectType::Dictionary(d) if d.values().any(|h| linked(&h)) => "dictionary",
            ObjectType::Group(g) if g.entities.iter().any(linked) => "GROUP",
            ObjectType::SortEntitiesTable(t) if t.entries().any(|e| linked(&e.entity_handle)) => {
                "draw order"
            }
            _ => continue,
        };
        return reject(id, kind);
    }
    if let Some(id) = doc
        .object_xdata
        .iter()
        .filter_map(|(&id, d)| xdata(d).then_some(id))
        .min()
    {
        return reject(id, "object XDATA");
    }
    Ok(())
}

pub(super) fn same_object(a: &ObjectType, b: &ObjectType) -> bool {
    let same = match (a, b) {
        (ObjectType::XRecord(x), ObjectType::XRecord(y)) => {
            x.owner == y.owner
                && x.reactors == y.reactors
                && x.xdictionary_handle == y.xdictionary_handle
                && x.cloning_flags == y.cloning_flags
                && x.entries_complete
                && y.entries_complete
                && x.entries == y.entries
                // DXF reconstructs a reference stream from the typed entries;
                // DWG can store the same links in a separate handle vector.
                && x.get_references() == y.get_references()
        }
        (ObjectType::Group(x), ObjectType::Group(y)) => {
            x.owner == y.owner
                && x.unnamed == y.unnamed
                && (x.unnamed || x.name == y.name)
                && x.description == y.description
                && x.entities == y.entities
                && x.selectable == y.selectable
        }
        (ObjectType::SortEntitiesTable(x), ObjectType::SortEntitiesTable(y)) => {
            x.owner_handle == y.owner_handle && x.block_owner_handle == y.block_owner_handle
        }
        (ObjectType::Dictionary(x), ObjectType::Dictionary(y)) => {
            // Writers may add standard dictionaries, but must not redirect
            // an existing named record or drop an extension dictionary entry.
            x.owner == y.owner
                && x.hard_owner == y.hard_owner
                && x.entries.iter().all(|(k, v)| y.get(k) == Some(*v))
        }
        _ => std::mem::discriminant(a) == std::mem::discriminant(b),
    };
    if !same && crate::cad_trace::is_enabled() {
        let fields = match (a, b) {
            (ObjectType::XRecord(x), ObjectType::XRecord(y)) => serde_json::json!({
                "xrecord":x.handle.value(),"owner":x.owner!=y.owner,"reactors":x.reactors!=y.reactors,
                "dictionary":x.xdictionary_handle!=y.xdictionary_handle,"flags":x.cloning_flags!=y.cloning_flags,
                "complete":[x.entries_complete,y.entries_complete],"entries":x.entries!=y.entries,
                "references":[x.object_references.len(),y.object_references.len()],
                "codes":x.entries.iter().zip(&y.entries).filter(|(a,b)|a!=b).take(4).map(|(a,b)|[a.code,b.code]).collect::<Vec<_>>() }),
            (ObjectType::Dictionary(x), ObjectType::Dictionary(y)) => serde_json::json!({
                "dictionary":x.handle.value(),"owner":x.owner!=y.owner,"hard":x.hard_owner!=y.hard_owner,
                "entries":x.entries.iter().filter(|(k,v)| y.get(k)!=Some(*v)).count()}),
            (ObjectType::Group(_), ObjectType::Group(_)) => serde_json::json!("group"),
            (ObjectType::SortEntitiesTable(_), ObjectType::SortEntitiesTable(_)) => {
                serde_json::json!("draw_order")
            }
            _ => serde_json::json!("type"),
        };
        crate::cad_trace!("writeback.object_change","fields"=>fields);
    }
    same
}
