-- Optional "home by" date for round trips, e.g. a trip that has to fit inside a school break.
ALTER TABLE watches ADD COLUMN return_by date;
ALTER TABLE watches ADD CONSTRAINT watches_return_by_fits CHECK (
    return_by IS NULL
    OR (trip_type = 'round_trip' AND min_nights IS NOT NULL
        AND return_by >= depart_from + min_nights)
);
