// SPDX-License-Identifier: MIT OR Apache-2.0
//! Plan rustc's ordered codegen-unit merges. Update the scores only for new
//! items in the destination, using an inverted index of their original users.

#[derive(Debug, Copy, Clone, Eq, PartialEq)]
pub struct Step {
    pub dst: usize,
    pub src: usize,
    pub overlap: usize,
    pub size: usize,
}

pub fn plan(
    mut sizes: Vec<usize>,
    limit: usize,
    offsets: &[usize],
    ids: &[usize],
    weights: &[usize],
) -> Vec<Step> {
    let n = sizes.len();
    assert!((1..=32).contains(&limit) && limit < n);
    assert!(sizes.is_sorted_by(|a, b| a >= b));
    let mut inverse = vec![0; weights.len() + 1];
    for &id in ids {
        inverse[id + 1] += 1;
    }
    for i in 1..inverse.len() {
        inverse[i] += inverse[i - 1];
    }
    let mut cursor = inverse[..weights.len()].to_vec();
    let mut users = vec![0; ids.len()];
    let row = |unit: usize| &ids[offsets[unit]..offsets[unit + 1]];
    for g in 0..n {
        for &id in row(g) {
            users[cursor[id]] = g;
            cursor[id] += 1;
        }
    }

    let mut present = vec![0u32; weights.len()];
    let mut scores = vec![0; n * limit];
    let mut extend = |dst: usize, src: usize, scores: &mut [usize]| {
        let bit = 1u32 << dst;
        for &id in row(src) {
            if present[id] & bit == 0 {
                present[id] |= bit;
                for &g in &users[inverse[id]..inverse[id + 1]] {
                    scores[dst * n + g] += weights[id];
                }
            }
        }
    };
    for g in 0..limit {
        extend(g, g, &mut scores);
    }
    let mut order: Vec<_> = (0..n).collect();
    let mut steps = Vec::with_capacity(n - limit);
    while order.len() > limit {
        let dst = order[limit - 1];
        let mut best = limit;
        let mut overlap = 0;
        for (i, &g) in order.iter().enumerate().skip(limit) {
            if sizes[g] <= overlap {
                break;
            }
            let shared = scores[dst * n + g];
            if shared > overlap {
                best = i;
                overlap = shared;
            }
        }
        let src = order.swap_remove(best);
        sizes[dst] += sizes[src] - overlap;
        steps.push(Step {
            dst,
            src,
            overlap,
            size: sizes[dst],
        });
        if order.len() > limit {
            // Mirror rustc's swap_remove and stable reordering, including ties.
            if best < order.len() {
                let end = best
                    + 1
                    + order[best + 1..].partition_point(|&k| sizes[k] > sizes[order[best]]);
                order[best..end].rotate_left(1);
            }
            let pos = order[..limit - 1].partition_point(|&k| sizes[k] >= sizes[dst]);
            order[pos..limit].rotate_right(1);
            extend(dst, src, &mut scores);
        }
    }
    steps
}
