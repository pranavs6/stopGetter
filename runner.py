#!/usr/bin/env python3

import pandas as pd
import os
from concurrent.futures import ThreadPoolExecutor, as_completed
from tqdm import tqdm
from getter_backend import process_route

def process_route_wrapper(route_id):
    """Wrapper to process a single route and handle errors"""
    try:
        stop_rows, polyline_str, stats = process_route(route_id)
        
        # If there's only one stop, set polyline to "1"
        if len(stop_rows) == 1:
            polyline_str = "1"
            
        return {
            "success": True,
            "route_id": route_id,
            "stop_rows": stop_rows,
            "polyline": polyline_str,
            "stats": stats
        }
    except ValueError as e:
        # Check if it's a GIMS not found error
        if "not found in GIMS" in str(e):
            return {
                "success": False,
                "route_id": route_id,
                "error": str(e),
                "skip_reason": "not_in_gims"
            }
        return {
            "success": False,
            "route_id": route_id,
            "error": str(e)
        }
    except Exception as e:
        import traceback
        error_msg = str(e) if str(e) else traceback.format_exc().split('\n')[-2]
        return {
            "success": False,
            "route_id": route_id,
            "error": error_msg
        }

def main():
    # Read route IDs from CSV
    route_ids_df = pd.read_csv("./files/routeIds.csv")
    route_ids = route_ids_df["route_id"].tolist()
    
    # Load existing CRM data from source
    source_crm_path = "./output/crm_gtfs_02032026.csv"
    output_crm_path = "./output/crm_gtfs_02032026.csv"
    
    if os.path.exists(output_crm_path):
        crm_df = pd.read_csv(output_crm_path)
    elif os.path.exists(source_crm_path):
        crm_df = pd.read_csv(source_crm_path)
    else:
        crm_df = pd.DataFrame()
    
    # Initialize output lists
    all_stats = []
    all_polylines = []
    all_stop_rows = []
    processed_route_ids = set()
    skipped_gims = []
    
    print(f"\n{'='*60}")
    print(f"Processing {len(route_ids)} routes in parallel...")
    print(f"{'='*60}\n")
    
    # Process routes in parallel with progress bar
    max_workers = 4  # Adjust based on your system
    
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        # Submit all jobs
        futures = {executor.submit(process_route_wrapper, route_id): route_id 
                   for route_id in route_ids}
        
        # Process results as they complete with progress bar
        completed = 0
        with tqdm(total=len(route_ids), 
                  desc="Routes", 
                  bar_format='{desc}: {percentage:3.0f}%|{bar}| {n}/{total} [{elapsed}<{remaining}]',
                  ncols=80) as pbar:
            for future in as_completed(futures):
                result = future.result()
                
                if result["success"]:
                    route_id = result["route_id"]
                    processed_route_ids.add(str(route_id))
                    
                    # Collect data
                    all_stop_rows.extend(result["stop_rows"])
                    all_stats.append(result["stats"])
                    all_polylines.append({
                        "route_id": route_id,
                        "polyline": result["polyline"]
                    })
                    
                    # Remove existing rows for this route from CRM
                    crm_df = crm_df[crm_df["Route ID"].astype(str) != str(route_id)]
                    
                    # Add new rows for this route
                    new_rows_df = pd.DataFrame(result["stop_rows"])
                    crm_df = pd.concat([crm_df, new_rows_df], ignore_index=True)
                    
                    # Save CRM after each route
                    crm_df_sorted = crm_df.sort_values(["Route ID", "Sequence"]).reset_index(drop=True)
                    crm_df_sorted.to_csv(output_crm_path, index=False)
                    
                    # Save stats summary after each route
                    stats_df = pd.DataFrame(all_stats)
                    stats_df.to_csv("./output/route_stats_summary.csv", index=False)
                    
                    # Save polylines after each route
                    polylines_df = pd.DataFrame(all_polylines)
                    polylines_df.to_csv("./output/route_polylines.csv", index=False)
                    
                    completed += 1
                    pbar.set_postfix_str(f"✓ route_{route_id}")
                else:
                    # Check if skipped due to GIMS
                    if result.get("skip_reason") == "not_in_gims":
                        skipped_gims.append(result["route_id"])
                        tqdm.write(f"⊘ Route {result['route_id']}: Skipped (not in GIMS)")
                    else:
                        tqdm.write(f"✗ Route {result['route_id']}: {result['error']}")
                
                pbar.update(1)
    
    print(f"\n✓ All outputs saved to ./output/")
    
    # Print final summary
    print(f"\n{'='*60}")
    print("FINAL SUMMARY")
    print(f"{'='*60}")
    print(f"Total routes processed: {len(all_stats)}")
    print(f"Total routes skipped (not in GIMS): {len(skipped_gims)}")
    if skipped_gims:
        print(f"  Skipped route IDs: {', '.join(map(str, skipped_gims[:10]))}{'...' if len(skipped_gims) > 10 else ''}")
    print(f"Total normal stops: {sum(s['normal_stop_count'] for s in all_stats)}")
    print(f"Total hidden stops fixed: {sum(s['hidden_stop_count'] for s in all_stats)}")
    print(f"Total final stops: {sum(s['final_fixed_stop_count'] for s in all_stats)}")
    print(f"{'='*60}\n")

if __name__ == "__main__":
    main()
