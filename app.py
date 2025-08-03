# app.py
from flask import Flask, render_template, request, redirect, url_for, g, current_app
import sqlite3
import os
import json
import asyncio
from playwright.async_api import async_playwright, TimeoutError as PlaywrightTimeoutError

app = Flask(__name__)
app.config['DATABASE'] = 'court_data.db'

# --- Database Functions ---

def init_db():
    """Initializes the SQLite database."""
    # Ensure this runs within an application context
    with current_app.app_context():
        db = get_db()
        cursor = db.cursor()
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS queries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                case_type TEXT NOT NULL,
                case_number TEXT NOT NULL,
                filing_year TEXT NOT NULL,
                query_time TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                raw_response TEXT,
                parsed_data TEXT,
                status TEXT
            )
        ''')
        db.commit()
        print("Database initialized.")

def get_db():
    """Returns a database connection. Creates one if it doesn't exist."""
    # Access g from the current application context
    if 'db' not in g:
        g.db = sqlite3.connect(
            current_app.config['DATABASE'],
            detect_types=sqlite3.PARSE_DECLTYPES,
            check_same_thread=False
        )
        g.db.row_factory = sqlite3.Row  # This makes rows behave like dictionaries
    return g.db

@app.teardown_appcontext
def close_db(e=None):
    """Closes the database connection at the end of the request."""
    # Access g from the current application context
    db = g.pop('db', None)
    if db is not None:
        db.close()

def add_query_log(case_type, case_number, filing_year, raw_response, parsed_data, status):
    """Logs a query and its response to the database."""
    db = get_db()
    cursor = db.cursor()
    cursor.execute(
        "INSERT INTO queries (case_type, case_number, filing_year, raw_response, parsed_data, status) VALUES (?, ?, ?, ?, ?, ?)",
        (case_type, case_number, filing_year, raw_response, json.dumps(parsed_data) if parsed_data else None, status)
    )
    db.commit()

# --- Web Scraping (Playwright Implementation for Delhi High Court) ---

async def scrape_court_data(case_type, case_number, filing_year):
    """
    Attempts to scrape court data from delhihighcourt.nic.in using Playwright.
    This function is tailored to the HTML structure provided for
    https://delhihighcourt.nic.in/app/get-case-type-status.
    It now extracts the main table data, navigates to the 'Orders' detail page,
    and extracts all available PDF links from the table on that page.
    """
    base_url = "https://delhihighcourt.nic.in"
    target_url = f"{base_url}/app/get-case-type-status"
    raw_html_content = ""
    parsed_data = {
        "parties": "N/A",
        "filing_date": "N/A",
        "next_hearing_date": "N/A",
        "orders": [] # This will now contain detailed order information from the sub-table
    }
    status_message = "An unexpected error occurred."
    success = False

    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=False) # Set to False for debugging
            page = await browser.new_page()
            await page.goto(target_url, wait_until='domcontentloaded')

            print("Page loaded. Waiting for 5 seconds before proceeding...")
            await asyncio.sleep(5) # Wait for 5 seconds
            print("Resuming scraping after 5 seconds.")
            
            # --- Added networkidle wait after initial load ---
            print("DEBUG: Waiting for network to be idle after initial page load...")
            await page.wait_for_load_state('networkidle', timeout=20000)
            print("DEBUG: Network idle after initial page load.")
            # --- End of added wait ---

            raw_html_content = await page.content()

            # Fill the form fields using their IDs
            await page.select_option('#case_type', value=case_type)
            await page.fill('#case_number', case_number)
            await page.select_option('#case_year', value=filing_year)

            # --- CAPTCHA Handling ---
            # The CAPTCHA code is directly in a span with id="captcha-code"
            # and also in a hidden input with id="randomid".
            # We will read the visible captcha and use it.
            captcha_code = await page.text_content('#captcha-code')
            if not captcha_code:
                print("DEBUG: CAPTCHA code element not found or empty on initial page.")
                raise Exception("Could not read CAPTCHA code from the page. CAPTCHA element not found or empty.")

            print(f"DEBUG: Read CAPTCHA code: {captcha_code}")
            await page.fill('#captchaInput', captcha_code)
            # The hidden randomid input also needs to be set, as per the HTML
            await page.evaluate(f"document.getElementById('randomid').value = '{captcha_code}';")

            # Click the submit button
            await page.click('#search')

            print("Submit button clicked. Waiting for 3 seconds for results table to load...")
            await asyncio.sleep(3) # Wait for 3 seconds after submit
            print("Resuming after 3-second post-submit delay.")

            # --- Added networkidle wait after submit ---
            print("DEBUG: Waiting for network to be idle after submit...")
            await page.wait_for_load_state('networkidle', timeout=25000) # Increased timeout
            print("DEBUG: Network idle after submit.")
            # --- End of added wait ---

            # Wait for the main results table to appear
            try:
                await page.wait_for_selector('#caseTable_wrapper', state='visible', timeout=25000) # Increased timeout
                print("DEBUG: Main caseTable_wrapper is visible.")
            except PlaywrightTimeoutError:
                print("DEBUG: Main caseTable_wrapper did not become visible within timeout.")
                raw_html_content = await page.content() # Get content to see error messages
                status_message = "Main results table did not load. Possible CAPTCHA failure or no results."
                success = False
                return {
                    "success": success,
                    "message": status_message,
                    "data": parsed_data,
                    "raw_response": raw_html_content
                }

            raw_html_content = await page.content()
            # print("DEBUG: Content after main search:\n", raw_html_content[:2000]) # Print first 2000 chars for debug

            # --- Parsing Results from the main table ---
            rows = await page.locator('#caseTable tbody tr').all()
            print(f"DEBUG: Found {len(rows)} rows in the main caseTable.")

            if rows:
                main_table_case_details = []
                for row_locator in rows:
                    cells = await row_locator.locator('td').all_text_contents()
                    if len(cells) >= 4:
                        s_no = cells[0].strip()
                        diary_case_no_status = cells[1].strip()
                        petitioner_respondent = cells[2].strip()
                        listing_date_court_no = cells[3].strip()

                        orders_link_locator = row_locator.locator('a:has-text("Orders")')
                        orders_href = await orders_link_locator.get_attribute('href')
                        #print(f"DEBUG: Found Orders link: {orders_href}")

                        main_table_case_details.append({
                            "s_no": s_no,
                            "diary_case_no_status": diary_case_no_status,
                            "parties": petitioner_respondent,
                            "listing_date_court_no": listing_date_court_no,
                            "orders_detail_page_link": orders_href
                        })

                if main_table_case_details:
                    first_case_main_table = main_table_case_details[0]
                    parsed_data["parties"] = first_case_main_table.get("parties", "N/A")
                    parsed_data["next_hearing_date"] = first_case_main_table.get("listing_date_court_no", "N/A")
                    parsed_data["filing_date"] = "Not directly available in main table"

                    status_message = "Data fetched from main table."
                    success = True

                    # --- Navigate to Orders Detail Page and Extract ALL PDFs/Data ---
                    detail_page_url = first_case_main_table.get("orders_detail_page_link")
                    if detail_page_url:
                        try:
                            if not detail_page_url.startswith('http'):
                                detail_page_url = base_url + detail_page_url

                            #print(f"DEBUG: Navigating to detail page: {detail_page_url}")
                            await page.goto(detail_page_url, wait_until='domcontentloaded', timeout=25000) # Increased timeout
                            
                            # --- More robust waiting on detail page ---
                            print("DEBUG: On detail page. Waiting for network to be idle...")
                            await page.wait_for_load_state('networkidle', timeout=25000) # Increased timeout
                            print("DEBUG: Network idle on detail page.")

                            print("DEBUG: Waiting for detail page table rows to be visible...")
                            try:
                                await page.wait_for_selector('#caseTable tbody tr', state='visible', timeout=25000) # Increased timeout
                                print("DEBUG: Detail page table rows are visible.")
                                await asyncio.sleep(2) # Small additional pause for content to settle
                                print("DEBUG: Additional 2-second pause on detail page completed.")
                            except PlaywrightTimeoutError:
                                print("DEBUG: Detail page table rows did not become visible within timeout.")
                                status_message += " (Detail page table did not load)."
                                print("DEBUG: Detail page content (if table not visible):\n", (await page.content())[:2000])
                                
                            detail_table_rows = await page.locator('#caseTable tbody tr').all()
                            print(f"DEBUG: Found {len(detail_table_rows)} rows in the detail page caseTable.")
                            
                            if not detail_table_rows:
                                print("DEBUG: No rows found in detail page table. Full page content:\n", (await page.content())[:5000])


                            extracted_orders = []

                            for detail_row_locator in detail_table_rows:
                                detail_cells = await detail_row_locator.locator('td').all()

                                if len(detail_cells) >= 5:
                                    s_no_detail = await detail_cells[0].text_content()
                                    
                                    case_order_link_info = {"text": "", "link": ""}
                                    case_order_link_locator = detail_cells[1].locator('a')
                                    if await case_order_link_locator.count() > 0:
                                        case_order_text = await case_order_link_locator.text_content()
                                        case_order_href = await case_order_link_locator.get_attribute('href')
                                        if case_order_href:
                                            if not case_order_href.startswith('http'):
                                                case_order_href = base_url + case_order_href
                                            case_order_link_info = {"text": case_order_text.strip(), "link": case_order_href}
                                        else:
                                            case_order_link_info = {"text": case_order_text.strip(), "link": ""}
                                    else:
                                        case_order_link_info = {"text": await detail_cells[1].text_content(), "link": ""}


                                    corrigendum_link_info = {"text": "", "link": ""}
                                    corrigendum_link_locator = detail_cells[3].locator('a')
                                    if await corrigendum_link_locator.count() > 0:
                                        corrigendum_text = await corrigendum_link_locator.text_content()
                                        corrigendum_href = await corrigendum_link_locator.get_attribute('href')
                                        if corrigendum_href:
                                            if not corrigendum_href.startswith('http'):
                                                corrigendum_href = base_url + corrigendum_href
                                            corrigendum_link_info = {"text": corrigendum_text.strip(), "link": corrigendum_href}
                                        else:
                                            corrigendum_link_info = {"text": corrigendum_text.strip(), "link": ""}
                                    else:
                                        corrigendum_link_info = {"text": await detail_cells[3].text_content(), "link": ""}


                                    hindi_order_link_info = {"text": "", "link": ""}
                                    hindi_order_link_locator = detail_cells[4].locator('a')
                                    if await hindi_order_link_locator.count() > 0:
                                        hindi_order_text = await hindi_order_link_locator.text_content()
                                        hindi_order_href = await hindi_order_link_locator.get_attribute('href')
                                        if hindi_order_href:
                                            if not hindi_order_href.startswith('http'):
                                                hindi_order_href = base_url + hindi_order_href
                                            hindi_order_link_info = {"text": hindi_order_text.strip(), "link": hindi_order_href}
                                        else:
                                            hindi_order_link_info = {"text": hindi_order_text.strip(), "link": ""}
                                    else:
                                        hindi_order_link_info = {"text": await detail_cells[4].text_content(), "link": ""}


                                    extracted_orders.append({
                                        "s_no": s_no_detail.strip(),
                                        "case_order_link": case_order_link_info,
                                        "date_of_order": (await detail_cells[2].text_content()).strip(),
                                        "corrigendum_link": corrigendum_link_info,
                                        "hindi_order_link": hindi_order_link_info
                                    })
                            
                            parsed_data["orders"] = extracted_orders
                            status_message += " Detailed orders/judgments extracted from detail page."
                            #print(f"DEBUG: extracted_orders (from detail page): {extracted_orders}")

                        except PlaywrightTimeoutError:
                            status_message += " (Timeout navigating to or parsing detail page. Check if the 'Orders' link leads to a valid page or if its structure changed)."
                            print(f"DEBUG: PlaywrightTimeoutError on detail page: {detail_page_url}")
                        except Exception as e:
                            status_message += f" (Error on detail page: {e})."
                            print(f"DEBUG: Exception on detail page: {e}")
                    else:
                        status_message += " (No 'Orders' detail link found for this case in the main table)."
                        print("DEBUG: No 'Orders' detail link found in the main table.")
                else:
                    status_message = "No case data found for the given criteria in the main table."
                    success = False
                    print("DEBUG: No main table case details found.")
            else:
                status_message = "No results table rows found on the main page, or an error occurred on the court website."
                success = False
                print("DEBUG: No main table rows found.")

    except PlaywrightTimeoutError as e:
        status_message = f"Page navigation or element not found timed out: {e}. The website might be slow, or its structure changed, or CAPTCHA failed."
        success = False
        print(f"DEBUG: PlaywrightTimeoutError during initial page load/form submission: {e}")
    except Exception as e:
        status_message = f"An unexpected error occurred during scraping: {e}"
        success = False
        print(f"DEBUG: General Exception during scraping: {e}")
    finally:
        if 'browser' in locals() and browser:
            await browser.close()

    return {
        "success": success,
        "message": status_message,
        "data": parsed_data,
        "raw_response": raw_html_content
    }

# --- Flask Routes ---

@app.route('/')
def index():
    """Renders the main form page."""
    return render_template('index.html')

@app.route('/search', methods=['POST'])
async def search():
    """Handles form submission, performs scraping, logs, and displays results."""
    case_type = request.form['case_type']
    case_number = request.form['case_number']
    filing_year = request.form['filing_year']

    # Call the async scraping function
    result = await scrape_court_data(case_type, case_number, filing_year)

    raw_response = result.get("raw_response", "N/A")
    parsed_data = result.get("data")
    status = "SUCCESS" if result.get("success") else "FAILED"
    message = result.get("message", "An unexpected error occurred.")

    add_query_log(case_type, case_number, filing_year, raw_response, parsed_data, status)

    if result.get("success"):
        return render_template('results.html',
                               success=True,
                               case_type=case_type,
                               case_number=case_number,
                               filing_year=filing_year,
                               data=parsed_data)
    else:
        return render_template('results.html',
                               success=False,
                               message=message,
                               case_type=case_type,
                               case_number=case_number,
                               filing_year=filing_year)

if __name__ == '__main__':
    
    # Initialize database within an app context
    with app.app_context():
        init_db()
    app.run(debug=True)
