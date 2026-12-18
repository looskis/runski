// SPDX-License-Identifier: MIT OR Apache-2.0
// Included inside rustc_monomorphize::collector. Expand a batch of independent
// items through rustc's own query logic, then record their edges in input order.
#[derive(Copy, Clone)]
struct Pending<'tcx> {
    item: Spanned<MonoItem<'tcx>>,
    parent: Option<usize>,
}

pub(crate) fn collect_crate_mono_items<'tcx>(
    tcx: TyCtxt<'tcx>,
    strategy: MonoItemCollectionStrategy,
) -> (Vec<MonoItem<'tcx>>, UsageMap<'tcx>) {
    use rustc_data_structures::fx::FxHashSet;

    #[cfg(rust100)]
    if !tcx.sess.opts.unstable_opts.offload.is_empty() {
        return original_collect(tcx, strategy);
    }
    let again = match strategy {
        MonoItemCollectionStrategy::Lazy => MonoItemCollectionStrategy::Lazy,
        MonoItemCollectionStrategy::Eager => MonoItemCollectionStrategy::Eager,
    };
    let mut pending: Vec<_> = collect_roots(tcx, strategy)
        .into_iter()
        .map(|root| Pending {
            item: dummy_spanned(root),
            parent: None,
        })
        .collect();
    let limit = tcx.recursion_limit();
    let mut paths: Vec<(Option<DefId>, Option<usize>)> = Vec::new();
    let mut usage = UsageMap::new();
    let mut used = FxHashSet::default();
    let mut mentioned = FxHashSet::default();
    let mut split = pending.len();
    while !pending.is_empty() {
        // Process uses before mentions. A previously mentioned item can still
        // become used in a subsequent batch and must be expanded again.
        let mut batch = Vec::new();
        for (i, p) in pending.drain(..).enumerate() {
            if i < split {
                if used.insert(p.item.node) {
                    batch.push((p, CollectionMode::UsedItems));
                }
            } else if !used.contains(&p.item.node) && mentioned.insert(p.item.node) {
                batch.push((p, CollectionMode::MentionedItems));
            }
        }
        if batch.is_empty() {
            break;
        }
        let expanded: Vec<_> = rustc_data_structures::sync::par_map(batch.iter(), |&(p, mode)| {
            // Count the current definition along its own path. Rustc applies
            // its original recursion checks, including special drop glue rules.
            let mut depths = DefIdMap::default();
            if let MonoItem::Fn(inst) = p.item.node {
                let id = inst.def_id();
                let mut cursor = p.parent;
                let mut depth = 0;
                while let Some(index) = cursor {
                    let (def, parent) = paths[index];
                    depth += usize::from(def == Some(id));
                    cursor = parent;
                }
                if depth > 0 {
                    depths.insert(id, depth);
                }
            }
            expand_once(tcx, p.item, &mut depths, limit, mode)
        });
        assert_eq!(expanded.len(), batch.len());
        let mut other = Vec::new();
        for ((p, mode), (uses, mentions)) in batch.into_iter().zip(expanded) {
            if mode == CollectionMode::UsedItems {
                usage.record_used(p.item.node, &uses);
            } else {
                assert!(uses.is_empty());
            }
            if uses.is_empty() && mentions.is_empty() {
                continue;
            }
            let parent = Some(paths.len());
            let def = match p.item.node {
                MonoItem::Fn(inst) => Some(inst.def_id()),
                _ => None,
            };
            paths.push((def, p.parent));
            pending.extend(uses.into_iter().map(|item| Pending { item, parent }));
            other.extend(mentions.into_iter().map(|item| Pending { item, parent }));
        }
        split = pending.len();
        pending.append(&mut other);
    }
    let items: Vec<_> = tcx.with_stable_hashing_context(|mut hcx| {
        usage
            .used_map
            .keys()
            .map(|&node| node)
            .collect_sorted(&mut hcx, true)
    });
    assert_eq!(items.len(), used.len());
    if std::env::var_os("RUNSKI_RUST_VERIFY").is_some() {
        let (stock, original) = original_collect(tcx, again);
        assert!(items == stock, "collected items differ from rustc");
        for key in &stock {
            assert!(
                usage.used_map.get(key) == original.used_map.get(key),
                "use edges differ from rustc"
            );
        }
        eprintln!("verified {} collected items", items.len());
    }
    (items, usage)
}
