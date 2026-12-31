import pandas as pd
import geopandas
import pendulum
import io
import os
import requests

CRS = "WGS84"
PAGE_SIZE = 50000


def fetch_dataset(dataset_id, expected_columns):
    """Fetch every row of a DataSF dataset via the SODA /resource endpoint.

    The /api/id/<id>.csv export endpoint returns only 1,000 rows by default,
    which silently truncated the data. Here we page with $limit/$offset over a
    stable $order=:id and verify the row count against $select=count(*) so a
    partial download fails loudly instead of overwriting good data.
    """
    base_url = f"https://data.sfgov.org/resource/{dataset_id}.csv"
    count_response = requests.get(base_url, params={"$select": "count(*)"})
    count_response.raise_for_status()
    expected_count = int(pd.read_csv(io.BytesIO(count_response.content))["count"].iloc[0])

    frames = []
    offset = 0
    while True:
        response = requests.get(base_url, params={
            "$limit": PAGE_SIZE,
            "$offset": offset,
            "$order": ":id",
        })
        response.raise_for_status()
        page = pd.read_csv(io.BytesIO(response.content))
        if page.empty:
            break
        frames.append(page)
        offset += len(page)
        if offset >= expected_count:
            break

    df = pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()
    if len(df) != expected_count:
        raise RuntimeError(
            f"Dataset {dataset_id}: downloaded {len(df)} rows but count(*) "
            f"reports {expected_count}. Refusing to proceed with partial data.")
    missing = set(expected_columns) - set(df.columns)
    if missing:
        raise RuntimeError(
            f"Dataset {dataset_id}: missing expected columns {sorted(missing)}. "
            f"Got {sorted(df.columns)}")
    print(f"Dataset {dataset_id}: downloaded {len(df)} rows (count(*) = {expected_count})")
    return df

CRS = "WGS84"

def get_file_name(neighborhood_name):
    return ''.join(ch for ch in neighborhood_name if ch.isalnum())

def get_week_of_month(date):
    day = date.day
    if day > 0 and day <= 7:
        return 1
    elif day > 7 and day <= 14:
        return 2
    elif day > 14 and day <= 21:
        return 3
    elif day > 21 and day <= 28:
        return 4
    else:
        return 5

def week_aware_get_next_time(base_time, weekday, weekday_fallback, hour, week_mapping):
    # TODO: Fix this if the dataset ever gets fixed. The weekday_fallback is a
    # solution to multi-week schedules being null in the "weekday" column.
    # I have asked datasf to fix this issue.
    if pd.isna(weekday) and not pd.isna(weekday_fallback):
        weekday = weekday_fallback[0:3]

    next_time = get_next_time(base_time, weekday, hour)
    while not week_mapping.get(f"Week{get_week_of_month(next_time)}"):
        next_time = get_next_time(next_time, weekday, hour)
    return next_time

def get_next_time(base_time, weekday, hour):
    mapping = {"Mon": pendulum.MONDAY,
               "Tues": pendulum.TUESDAY,
               "Tue": pendulum.TUESDAY,
               "Wed": pendulum.WEDNESDAY,
               "Thu": pendulum.THURSDAY,
               "Fri": pendulum.FRIDAY,
               "Sat": pendulum.SATURDAY,
               "Sun": pendulum.SUNDAY}
    if weekday not in mapping:
        # probably a holiday
        return base_time.add(days=1).set(hour=hour, minute=0, second=0, microsecond=0)
    ret = base_time.next(mapping.get(weekday)).set(hour=hour, minute=0, second=0, microsecond=0)
    return ret

def get_readable_time(time):
    return f"{time.format('dddd')}, {time.format('MMMM')} {time.format('Do')} at {time.format('h:mm A')}"

def get_details_string(street_identifier, blockside, cleaning_time):
    return f"Car parked at {street_identifier} on the {blockside}. Cleaning will begin {get_readable_time(cleaning_time)}."

def generate_calendar_link(start_time, end_time, readable_details):
    embedded_details = readable_details.replace(" ", "+")
    start_time_str = start_time.strftime("%Y%m%dT%H%M00")
    end_time_str = end_time.strftime("%Y%m%dT%H%M00")
    return f"https://calendar.google.com/calendar/render?action=TEMPLATE&text=Street+Cleaning+Reminder&details={embedded_details}&dates={start_time_str}/{end_time_str}"

def get_readable_street_identifier(corridor, limits):
    limits = limits.replace("-", "and")
    return f"{corridor}, between {limits}"

def enrich_data(row):
    week_mapping = {f"Week{x}": row.get(f"Week{x}") for x in range(1, 6)}
    next_cleaning = week_aware_get_next_time(week_mapping=week_mapping,
                                             base_time=pendulum.now(tz='America/Los_Angeles'),
                                             weekday=row.get("WeekDay"), weekday_fallback=row.get("FullName"),
                                             hour=row.get("FromHour"))
    next_cleaning_end = next_cleaning.set(hour=row.get("ToHour"))
    next_next_cleaning = week_aware_get_next_time(week_mapping=week_mapping, base_time=next_cleaning,
                                                  weekday=row.get("WeekDay"), weekday_fallback=row.get("FullName"),
                                                  hour=row.get("FromHour"))
    next_next_cleaning_end = next_next_cleaning.set(hour=row.get("ToHour"))

    next_cleaning_str, next_next_cleaning_str, next_cleaning_end_str, next_next_cleaning_end_str = [
        datetime.strftime("%Y%m%dT%H%M00") for datetime in
        (next_cleaning, next_next_cleaning, next_cleaning_end, next_next_cleaning_end)]

    street_identifier = get_readable_street_identifier(row.get("Corridor"), row.get("Limits"))
    row["NextCleaning"] = next_cleaning.isoformat()
    row["NextNextCleaning"] = next_next_cleaning.isoformat()
    row["NextCleaningEnd"] = next_cleaning_end.isoformat()
    row["NextNextCleaningEnd"] = next_next_cleaning_end.isoformat()
    row["NextCleaningCalendarLink"] = generate_calendar_link(next_cleaning, next_cleaning_end,
                                                             get_details_string(street_identifier, row.get("BlockSide"),
                                                                                next_cleaning))
    row["NextNextCleaningCalendarLink"] = generate_calendar_link(next_next_cleaning, next_next_cleaning_end,
                                                                 get_details_string(street_identifier,
                                                                                    row.get("BlockSide"),
                                                                                    next_next_cleaning))
    row["StreetIdentifier"] = street_identifier
    row["FileName"] = get_file_name(row["NeighborhoodName"])
    return row

def apply_fn(group):
    return dict(sorted(zip(group["BlockSide"], group["metadata"])))

def split_neighborhoods_and_write_to_file(df):
    sorted_df = df.sort_values(by='FileName')
    names=sorted_df['FileName'].unique().tolist()
    for name in names:
        neighborhood_df = sorted_df.loc[sorted_df["FileName"]==name].drop(columns=["FileName", "NeighborhoodName"])
        name = name.replace(" ", "-").replace(".", "").replace("/", "")
        neighborhood_df.to_file(f"{os.environ['DATA_PATH']}/neighborhoods/{name}.geojson", driver="GeoJSON")

def main():
    neighborhoods = fetch_dataset("gfpk-269f", ["the_geom", "name"])
    neighborhoods["geometry"] = geopandas.GeoSeries.from_wkt(neighborhoods["the_geom"], crs=CRS)
    neighborhoods = neighborhoods[["geometry", "name"]]
    neighborhoods = neighborhoods.rename(columns={"name": "NeighborhoodName"})
    neighborhoods = geopandas.GeoDataFrame(neighborhoods, crs=CRS)
    neighborhoods["FileName"] = [get_file_name(x) for x in neighborhoods["NeighborhoodName"]]
    neighborhoods.to_file(f"{os.environ['DATA_PATH']}/neighborhoods.geojson", driver="GeoJSON")

    df = fetch_dataset("yhqp-riqs", ["corridor", "limits", "cnnrightleft", "blockside",
                                     "weekday", "fullname", "fromhour", "tohour", "week1",
                                     "week2", "week3", "week4", "week5", "holidays", "line"])
    # The SODA 3.x export endpoint returns lowercase API field names; map them
    # to the display names used throughout this script.
    df = df.rename(columns={"corridor": "Corridor", "limits": "Limits", "cnnrightleft": "CNNRightLeft",
                            "blockside": "BlockSide", "weekday": "WeekDay", "fullname": "FullName",
                            "fromhour": "FromHour", "tohour": "ToHour", "week1": "Week1", "week2": "Week2",
                            "week3": "Week3", "week4": "Week4", "week5": "Week5", "holidays": "Holidays",
                            "line": "Line"})
    df["BlockSide"] = df["BlockSide"].fillna(df["CNNRightLeft"])
    df = df.dropna(subset=["Line"])
    df["geometry"] = geopandas.GeoSeries.from_wkt(df["Line"], crs=CRS)
    df = geopandas.GeoDataFrame(df, crs=CRS)
    df = df.sjoin(neighborhoods, predicate="intersects")
    df = df[["Corridor", "Limits", "BlockSide", "WeekDay", "FullName", "FromHour", "ToHour", "Week1", "Week2", "Week3", "Week4", "Week5", "Holidays", "geometry", "NeighborhoodName"]]
    df["FromHour"] = df["FromHour"].astype(int)
    df["ToHour"] = df["ToHour"].astype(int)

    df = df.apply(enrich_data, axis=1)
    df = df[["Corridor", "Limits", "BlockSide", "geometry", "NeighborhoodName", "NextCleaning", "NextNextCleaning", "NextCleaningEnd", "NextNextCleaningEnd", "NextCleaningCalendarLink", "NextNextCleaningCalendarLink", "StreetIdentifier", "FileName"]]

    idx_min_next_cleaning = df.groupby(['geometry', 'BlockSide', 'NeighborhoodName'])['NextCleaning'].idxmin()
    idx_min_next_next_cleaning = df.groupby(['geometry', 'BlockSide', 'NeighborhoodName'])['NextNextCleaning'].idxmin()
    df_next_cleaning_min = df.loc[idx_min_next_cleaning].copy()
    df_next_cleaning_min['NextNextCleaning'] = df.loc[idx_min_next_next_cleaning, 'NextNextCleaning'].values
    df_next_next_cleaning_min = df.loc[idx_min_next_next_cleaning].copy()
    df_next_next_cleaning_min['NextCleaning'] = df.loc[idx_min_next_cleaning, 'NextCleaning'].values
    combined_df = pd.concat([df_next_cleaning_min, df_next_next_cleaning_min])
    combined_df = combined_df.drop_duplicates(subset=['geometry', 'BlockSide', 'NeighborhoodName', 'NextCleaning', 'NextNextCleaning'])

    columns = ['NextCleaning', 'NextNextCleaning', 'NextCleaningEnd', 'NextNextCleaningEnd', 'NextCleaningCalendarLink', 'NextNextCleaningCalendarLink']
    combined_df['metadata'] = combined_df[columns].to_dict(orient='records')
    combined_df = combined_df.drop(columns=columns)

    group_df = combined_df.groupby(["geometry"])[["BlockSide", "metadata"]].apply(apply_fn).reset_index(name='Sides')
    group_df = combined_df.merge(group_df, on="geometry").drop(columns=["BlockSide", "metadata"]).drop_duplicates(['geometry', 'NeighborhoodName'])

    split_neighborhoods_and_write_to_file(group_df)

if __name__ == "__main__":
    main()