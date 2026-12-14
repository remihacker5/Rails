"""
Leeds Rail Map Generator

This script generates an ASCII art map of railway lines in and around Leeds, UK.
It fetches OpenStreetMap (OSM) railway data from the Overpass API, rasterizes
the rail network onto a 2D grid, and outputs it as text with directional
characters representing track connections.

Key features:
- Fetches railway ways from OSM using Overpass API with caching
- Projects geographic coordinates to a 2D grid (accounts for latitude distortion)
- Uses a "thinning" algorithm to reduce rail lines to 1-pixel width
- Places directional characters based on track connectivity (N/E/S/W neighbors)
- Supports retry logic for unreliable network connections
"""

import json
import math
import os
from pathlib import Path
import time
import urllib.parse
import urllib.request

# Character constants for the output grid
NO_TRAIL = " "  # Empty cell (no rail track)
TRAIL = "="     # Default character for isolated/endpoints

# Approximate bounding box around Leeds, UK (south, west, north, east in decimal degrees)
# This defines the geographic area that will be mapped
LEEDS_BBOX = (53.72, -1.72, 53.88, -1.38)

# Overpass API endpoints for fetching OSM data
# Multiple URLs are used with retry logic to handle rate limiting and outages
OVERPASS_URL = "https://overpass-api.de/api/interpreter"
OVERPASS_URLS = [
    "https://overpass-api.de/api/interpreter",  # Primary endpoint
    "https://overpass.kumi.systems/api/interpreter",  # Backup endpoint
    "https://maps.mail.ru/osm/tools/overpass/api/interpreter",  # Fallback endpoint
]

# Automatically set working directory to the script's folder for consistent paths
script_dir = Path(__file__).resolve().parent
os.chdir(script_dir)


def fetch_leeds_rail_ways(
    bbox: tuple[float, float, float, float] = LEEDS_BBOX,
    cache_file: str = "leeds_rail_cache.json",
    timeout: int = 60,
    retries_per_url: int = 2,
) -> list[list[tuple[float, float]]]:
    """
    Fetch railway way geometries from Overpass API for the Leeds area.
    
    Args:
        bbox: Bounding box tuple (south, west, north, east) in decimal degrees
        cache_file: Path to JSON cache file; if exists, returns cached data instead of querying
        timeout: Request timeout in seconds
        retries_per_url: Number of retry attempts per URL when a request fails
    
    Returns:
        List of rail way geometries, where each geometry is a list of (lat, lon) coordinate tuples
    
    The function:
    1. Checks for existing cache file first to avoid unnecessary API calls
    2. Constructs an Overpass query that fetches railway ways within the bbox
       - Filters for railway="rail" tracks
       - Excludes yards, sidings, spurs, and crossovers (focuses on main lines)
    3. Queries multiple Overpass endpoints with retry logic to handle rate limits
    4. Parses the JSON response and extracts way geometries with at least 2 coordinates
    """
    # Check cache first - this avoids repeated API calls on subsequent runs
    if os.path.exists(cache_file):
        with open(cache_file, "r", encoding="utf-8") as f:
            payload = json.load(f)
    else:
        south, west, north, east = bbox
        
        # Construct Overpass API query to fetch railway ways in the bounding box
        query = f"""
        [out:json][timeout:45];
        (
          way["railway"="rail"]["service"!~"yard|siding|spur|crossover"]({south},{west},{north},{east});
        );
        out geom;
        """
        
        # Encode query as URL-encoded form data
        encoded = urllib.parse.urlencode({"data": query}).encode("utf-8")
        payload = None

        # Try each Overpass endpoint with retry logic
        for url in OVERPASS_URLS:
            for attempt in range(1, retries_per_url + 1):
                try:
                    print(f"Querying {url} (attempt {attempt}/{retries_per_url})...")
                    req = urllib.request.Request(
                        url,
                        data=encoded,
                        headers={"User-Agent": "LeedsRailAsciiMap/1.0"},  # Custom User-Agent header
                    )
                    with urllib.request.urlopen(req, timeout=timeout) as resp:
                        payload = json.loads(resp.read().decode("utf-8"))
                    break  # Success - exit retry loop for this URL
                except (TimeoutError, urllib.error.URLError) as exc:
                    print(f"  Failed ({exc})")
                    if attempt < retries_per_url:
                        time.sleep(2 * attempt)  # Exponential backoff between retries
            if payload is not None:
                break  # Success - exit URL loop

        # Handle failure case - all endpoints exhausted
        if payload is None:
            raise RuntimeError(
                "All Overpass endpoints timed out or failed. Try a smaller bbox or check your network/firewall."
            )

        # Save response to cache file for future runs
        with open(cache_file, "w", encoding="utf-8") as f:
            json.dump(payload, f)

    # Parse the Overpass response and extract way geometries
    lines: list[list[tuple[float, float]]] = []
    for el in payload.get("elements", []):
        if el.get("type") == "way" and "geometry" in el:
            # Convert geometry points to (lat, lon) tuples
            coords = [(pt["lat"], pt["lon"]) for pt in el["geometry"]]
            # Only include ways with at least 2 coordinates (valid line segments)
            if len(coords) >= 2:
                lines.append(coords)
    return lines


def _orthogonal_neighbors(
    has_trail: list[list[bool]], x: int, y: int
) -> list[tuple[int, int]]:
    """
    Find orthogonal (N/E/S/W) neighbors of a cell that contain rail tracks.
    
    Args:
        has_trail: 2D grid where True indicates a rail track exists
        x, y: Coordinates of the cell to check
    
    Returns:
        List of (x, y) tuples for neighboring cells with rails in N/E/S/W directions
    """
    height = len(has_trail)
    width = len(has_trail[0]) if height else 0
    neighbors: list[tuple[int, int]] = []
    
    # Check all four orthogonal directions: West, East, South, North
    for nx, ny in ((x, y - 1), (x + 1, y), (x, y + 1), (x - 1, y)):
        # Only include neighbors that are within bounds and contain a rail track
        if 0 <= nx < width and 0 <= ny < height and has_trail[ny][nx]:
            neighbors.append((nx, ny))
    return neighbors


def _can_place_trail(has_trail: list[list[bool]], x: int, y: int) -> bool:
    """
    Determine if placing a rail track at (x, y) maintains the 2-neighbor constraint.
    
    This function enforces that no cell in the trail grid has more than 2 
    orthogonal neighbors (N/E/S/W). This prevents branching junctions and keeps
    the map showing only simple line segments.
    
    Args:
        has_trail: Current rail track grid
        x, y: Position to check
    
    Returns:
        True if placing a track here is valid, False otherwise
    """
    # Already occupied - no need to check constraints
    if has_trail[y][x]:
        return True

    # Get orthogonal neighbors that already have tracks
    neighbors = _orthogonal_neighbors(has_trail, x, y)
    
    # If this position would create more than 2 neighbors, reject it
    if len(neighbors) > 2:
        return False
    
    # Also check that each neighbor doesn't already have >= 2 connections
    for nx, ny in neighbors:
        if len(_orthogonal_neighbors(has_trail, nx, ny)) >= 2:
            return False

    return True


def draw_line_1px(has_trail: list[list[bool]], x0: int, y0: int, x1: int, y1: int) -> None:
    """
    Draw a 1-pixel wide line between two points on the rail grid.
    
    This is a rasterized version of Bresenham's line algorithm that enforces
    the 2-neighbor constraint at each step. It draws lines in 4-connected 
    (Manhattan) fashion, avoiding diagonal connections.
    
    Args:
        has_trail: Grid to draw on (modified in-place)
        x0, y0: Starting point coordinates
        x1, y1: Ending point coordinates
    
    The algorithm:
    1. Uses Bresenham's line algorithm for efficient pixel placement
    2. At each step, checks if the cell can accept a rail track (2-neighbor constraint)
    3. Only places tracks where the constraint is satisfied
    """
    height = len(has_trail)
    width = len(has_trail[0]) if height else 0

    # Bresenham's line algorithm parameters
    dx = abs(x1 - x0)  # Absolute difference in x
    dy = abs(y1 - y0)  # Absolute difference in y
    sx = 1 if x0 < x1 else -1  # X direction (+1 or -1)
    sy = 1 if y0 < y1 else -1  # Y direction (+1 or -1)
    err = 0  # Error term for line approximation

    while True:
        # Check bounds and place track if constraint allows
        if 0 <= x0 < width and 0 <= y0 < height:
            if _can_place_trail(has_trail, x0, y0):
                has_trail[y0][x0] = True
        
        # Reached the endpoint - stop drawing
        if x0 == x1 and y0 == y1:
            break

        # Bresenham's decision logic
        if x0 == x1:
            y0 += sy  # Vertical line segment
        elif y0 == y1:
            x0 += sx  # Horizontal line segment
        elif abs(err + dy) <= abs(err - dx):
            err += dy
            x0 += sx  # Diagonal toward East/West
        else:
            err -= dx
            y0 += sy  # Diagonal toward North/South


def _trail_char_for_cell(has_trail: list[list[bool]], x: int, y: int) -> str:
    """
    Determine the ASCII character to display at a rail track cell based on connectivity.
    
    The character represents which directions have connected tracks:
    - N/E → backslash (\\) - diagonal connection in top-right
    - N/W → forward slash (/) - diagonal connection in top-left  
    - S/W → greater-than (>) - bottom-left connection
    - S/E → less-than (<) - bottom-right connection
    - N/S → vertical bar (|) - north-south line
    - W/E → equals (=) - horizontal line
    - Single direction or isolated → default characters
    
    Args:
        has_trail: Grid containing the rail track
        x, y: Cell coordinates
    
    Returns:
        ASCII character representing the track's connectivity pattern
    """
    height = len(has_trail)
    width = len(has_trail[0]) if height else 0

    # Check each direction for connected tracks (with bounds checking)
    n = y > 0 and has_trail[y - 1][x]      # North neighbor
    e = x < width - 1 and has_trail[y][x + 1]  # East neighbor
    s = y < height - 1 and has_trail[y + 1][x]  # South neighbor
    w = x > 0 and has_trail[y][x - 1]      # West neighbor

    # Return character based on which neighbors have tracks
    if n and e:
        return "\\"
    if n and w:
        return "/"
    if s and w:
        return ">"
    if s and e:
        return "<"
    if n and s:
        return "|"
    if w and e:
        return "="

    # Endpoints (1 neighbor) or isolated cells (0 neighbors) use default chars
    if n or s:
        return "|"
    if w or e:
        return "="
    return TRAIL


def render_trail_grid(has_trail: list[list[bool]]) -> list[list[str]]:
    """
    Convert the boolean rail grid into an ASCII art representation.
    
    Args:
        has_trail: 2D grid where True indicates a rail track exists
    
    Returns:
        2D list of ASCII characters representing the rail map
    """
    height = len(has_trail)
    width = len(has_trail[0]) if height else 0
    
    # Initialize grid with empty cells (no trail)
    grid = [[NO_TRAIL for _ in range(width)] for _ in range(height)]

    # Process each cell - convert True to appropriate ASCII character
    for y in range(height):
        for x in range(width):
            if has_trail[y][x]:
                grid[y][x] = _trail_char_for_cell(has_trail, x, y)

    return grid


def generate_leeds_rail_map(
    filename: str = "leeds_rail.txt",
    width: int = 200,
    height: int = 200,
    bbox: tuple[float, float, float, float] = LEEDS_BBOX,
) -> None:
    """
    Generate an ASCII art map of railway lines in Leeds.
    
    This is the main entry point for creating the rail map. It orchestrates:
    1. Fetching railway data from Overpass API
    2. Projecting geographic coordinates to a 2D grid
    3. Drawing rail lines with 1-pixel width
    4. Rendering ASCII characters based on track connectivity
    5. Writing the result to a text file
    
    Args:
        filename: Output file path for the generated map
        width: Grid width in cells (number of columns)
        height: Grid height in cells (number of rows)
        bbox: Bounding box (south, west, north, east) for the map area
    
    The function:
    - Fetches all railway ways within the bounding box
    - Applies latitude correction to preserve aspect ratio (maps are distorted at high latitudes)
    - Converts geographic coordinates to grid cell indices
    - Draws each rail segment as a 1-pixel wide line
    - Renders the final ASCII art with directional characters
    
    Note: The ~2:1 height:width ratio accounts for Leeds' latitude and character proportions.
    """
    # Step 1: Fetch railway way geometries from Overpass API
    ways = fetch_leeds_rail_ways(bbox)
    south, west, north, east = bbox

    # Apply latitude correction - maps are distorted at high latitudes
    # Convert mean latitude to radians for trigonometric calculations
    mean_lat = math.radians((south + north) * 0.5)
    cos_lat = math.cos(mean_lat)

    # Calculate spans (accounting for latitude distortion via cosine factor)
    lat_span = max(1e-6, north - south)
    lon_span = max(1e-6, (east - west) * cos_lat)  # Longitude span adjusted for latitude

    # Initialize empty grid to accumulate rail tracks
    has_trail = [[False for _ in range(width)] for _ in range(height)]

    # Helper function to convert geographic coordinates to grid cell indices
    def to_grid(lat: float, lon: float) -> tuple[int, int]:
        # X coordinate: longitude offset from west edge, scaled by aspect ratio
        gx = ((lon - west) * cos_lat) / lon_span * (width - 1)
        
        # Y coordinate: latitude offset from south edge (North is top of map, y=0)
        gy = (north - lat) / lat_span * (height - 1)
        
        return int(round(gx)), int(round(gy))

    # Step 2 & 3: Draw each rail segment as a 1-pixel wide line
    for coords in ways:
        for i in range(len(coords) - 1):
            # Convert start and end points to grid coordinates
            x0, y0 = to_grid(coords[i][0], coords[i][1])
            x1, y1 = to_grid(coords[i + 1][0], coords[i + 1][1])
            draw_line_1px(has_trail, x0, y0, x1, y1)

    # Step 4: Convert boolean grid to ASCII characters
    grid = render_trail_grid(has_trail)

    # Step 5: Write the ASCII art to file
    with open(filename, "w", encoding="utf-8") as f:
        f.write("\n".join("".join(row) for row in grid) + "\n")


if __name__ == "__main__":
    # Generate a 1000x1000 pixel rail map and save to rail_map.txt
    generate_leeds_rail_map(filename="rail_map.txt", width=1000, height=1000)
    print("Generated rail_map.txt")