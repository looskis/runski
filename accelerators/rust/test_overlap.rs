// SPDX-License-Identifier: MIT OR Apache-2.0
mod overlap;

use overlap::Step;
use std::collections::BTreeSet;

// Independent slow model. Recompute every intersection and stable-sort the
// entire list on each step, including ties after swap_remove.
fn reference(
    mut sizes: Vec<usize>,
    limit: usize,
    mut sets: Vec<BTreeSet<usize>>,
    weights: &[usize],
) -> Vec<Step> {
    let mut order: Vec<_> = (0..sizes.len()).collect();
    let mut steps = Vec::new();
    while order.len() > limit {
        order.sort_by_key(|&i| std::cmp::Reverse(sizes[i]));
        let dst = order[limit - 1];
        let mut best = limit;
        let mut overlap = 0;
        for (index, &src) in order.iter().enumerate().skip(limit) {
            let score = sets[dst]
                .intersection(&sets[src])
                .map(|&id| weights[id])
                .sum();
            if score > overlap {
                overlap = score;
                best = index;
            }
        }
        let src = order.swap_remove(best);
        let mut extra = std::mem::take(&mut sets[src]);
        sets[dst].append(&mut extra);
        sizes[dst] += sizes[src] - overlap;
        steps.push(Step {
            dst,
            src,
            overlap,
            size: sizes[dst],
        });
    }
    steps
}

#[test]
fn choices_match_recomputed_intersections() {
    let mut seed = 7u32;
    let mut next = || {
        seed = seed.wrapping_mul(1664525).wrapping_add(1013904223);
        (seed >> 16) as usize
    };
    for limit in [1, 2, 4, 16, 32] {
        for width in [0, 1, 8, 24] {
            for count in [limit + 1, limit + 6, limit + 40] {
                let weights: Vec<_> = (0..width).map(|_| next() % 4 + 1).collect();
                let mut groups = Vec::new();
                for _ in 0..count {
                    let members: BTreeSet<_> = (0..width).filter(|_| next() % 3 == 0).collect();
                    let size = next() % 4 + members.iter().map(|&id| weights[id]).sum::<usize>();
                    groups.push((size, members));
                }
                groups.sort_by_key(|g| std::cmp::Reverse(g.0));
                let (sizes, sets): (Vec<_>, Vec<_>) = groups.into_iter().unzip();
                let mut ids = Vec::new();
                let mut offsets = vec![0];
                for set in &sets {
                    ids.extend(set.iter().copied());
                    offsets.push(ids.len());
                }
                assert_eq!(
                    overlap::plan(sizes.clone(), limit, &offsets, &ids, &weights),
                    reference(sizes, limit, sets, &weights),
                );
            }
        }
    }
}
