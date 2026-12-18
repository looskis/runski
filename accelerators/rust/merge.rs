// SPDX-License-Identifier: MIT OR Apache-2.0
// Included inside rustc_monomorphize::partitioning.
fn batch_merges<'tcx>(
    units: &mut Vec<CodegenUnit<'tcx>>,
    contents: &mut UnordMap<Symbol, Vec<Symbol>>,
    limit: usize,
) -> Vec<crate::overlap::Step> {
    use rustc_data_structures::fx::FxHashMap;
    // Use rustc's existing loop for configurations beyond the score table.
    if !(1..=32).contains(&limit) || units.len() > 4096 || units.len() <= limit {
        return vec![];
    }
    units.sort_by_key(|cgu| cmp::Reverse(cgu.size_estimate()));
    let mut ids = Vec::new();
    let mut offsets = vec![0];
    let mut sizes = Vec::with_capacity(units.len());
    let mut weights = Vec::new();
    let mut keys = FxHashMap::default();
    for cgu in units.iter() {
        sizes.push(cgu.size_estimate());
        for (&item, details) in cgu.items() {
            if details.inlined {
                let id = *keys.entry(item).or_insert_with(|| {
                    weights.push(details.size_estimate);
                    weights.len() - 1
                });
                assert_eq!(weights[id], details.size_estimate);
                ids.push(id);
            }
        }
        offsets.push(ids.len());
    }
    drop(keys);
    let plan = crate::overlap::plan(sizes.clone(), limit, &offsets, &ids, &weights);
    if std::env::var_os("RUNSKI_RUST_VERIFY").is_some() {
        // The original loop will run, checking each choice against the plan.
        return plan;
    }

    // Each tail slot is consumed exactly once. Perform the actual moves in
    // their original order, computing the final unit sizes just once.
    let mut slots: Vec<_> = units.drain(..).map(Some).collect();
    let mut priority: Vec<_> = (0..limit).collect();
    for (index, step) in plan.iter().enumerate() {
        let d = step.dst;
        let s = step.src;
        assert_eq!(d, priority[limit - 1]);
        assert!(s >= limit && step.overlap <= sizes[s]);
        assert_eq!(sizes[d] + sizes[s] - step.overlap, step.size);
        sizes[d] = step.size;
        let mut take = slots[s].take().expect("unit consumed twice");
        let dst = slots[d].as_mut().unwrap();
        dst.items_mut().append(take.items_mut());
        let mut names = contents.remove(&take.name()).unwrap();
        contents.get_mut(&dst.name()).unwrap().append(&mut names);
        if index + 1 < plan.len() {
            let pos = priority[..limit - 1].partition_point(|&g| sizes[g] >= sizes[d]);
            priority[pos..].rotate_right(1);
        }
    }
    assert!(slots[limit..].iter().all(Option::is_none));
    for d in priority {
        let mut unit = slots[d].take().unwrap();
        unit.compute_size_estimate();
        assert_eq!(unit.size_estimate(), sizes[d]);
        units.push(unit);
    }
    vec![]
}
