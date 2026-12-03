Task 3: WhatsApp Bot with Database Integration
Objective
Create a small relational database (using MySQL, PostgreSQL, SQLite, or any database you are comfortable with) pre-loaded with sample advertising/marketing spend data. Then build a WhatsApp bot that accepts natural language queries and returns accurate results by querying the database automatically.
Database Setup
Design and populate a database with realistic sample data. The schema should cover typical advertising analytics, for example:
•      Campaigns table: campaign ID, campaign name, platform (Meta, Google, etc.), status
•      Daily spends table: date, campaign ID, amount spent, impressions, clicks, conversions
•      Ad sets / Ad groups table: ad set name, campaign ID, targeting summary, budget
You are free to design the schema as you see fit. The key is that it should support the types of queries listed below.
WhatsApp Bot Behaviour
The bot should accept natural language prompts from the user via WhatsApp and translate them into appropriate SQL queries behind the scenes. Example prompts the bot should handle:
•      “What is today's total spend?”
•      “Which campaign spent the most this week?”
•      “Show me the top 3 campaigns by conversions yesterday.”
•      “What is the average CPC for Campaign X?”
•      “Compare spend between Meta and Google for the last 7 days.”
•      “How much did we spend on Campaign Y in July?”
The bot should respond in a clean, readable format (e.g., “Today's total spend is ₹1,000 across 5 active campaigns.”).
Requirements
•      Use any WhatsApp API integration method (e.g., Twilio, WhatsApp Business API, or a similar service).
•      The bot should parse the user's message, identify the intent, generate the correct SQL query, execute it, and return a human-readable response.
•      You may use an LLM (e.g., OpenAI, Claude API) for natural language to SQL conversion, or build your own intent-parsing logic.
•      Handle invalid or unclear queries gracefully (e.g., “I didn't understand that. Could you rephrase?”).
•      Include at least 30 days of sample data in the database so queries return meaningful results.
Deliverables
•      Database schema and seed data script (SQL file or migration script).
•      Bot application code with clear setup instructions.
•      A README covering: database setup, WhatsApp API configuration, how to run the bot, and example queries with expected outputs.
•      A short demo video or screenshots showing the bot responding to at least 5 different queries.