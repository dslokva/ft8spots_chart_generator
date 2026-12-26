import re
import bz2
import clickhouse_driver
from datetime import datetime


def read_mysql_dump_in_batches(file_path, is_bz2=False, batch_size=300000):
    """Генератор, который читает MySQL дамп блоками и возвращает данные для вставки"""
    if is_bz2:
        file = bz2.open(file_path, "rt", encoding='utf-8')
    else:
        file = open(file_path, 'r', encoding='utf-8')

    buffer = ""
    current_batch = []
    total_rows = 0

    try:
        for line in file:
            buffer += line

            # Ищем INSERT-блоки в текущем буфере
            while True:
                insert_match = re.search(r'INSERT INTO `report` VALUES (.*?);', buffer, re.DOTALL)
                if not insert_match:
                    break

                # Извлекаем найденный INSERT-блок
                insert_block = insert_match.group(1)
                buffer = buffer[insert_match.end():]

                # Разбираем строки в блоке
                rows = re.findall(r'\(([^)]+)\)', insert_block)
                for row in rows:
                    # Разбиваем значения в строке
                    values = [v.strip() for v in row.split(',')]

                    # Обрабатываем NULL значения и строки
                    processed_values = []
                    for v in values:
                        if v == 'NULL':
                            processed_values.append(None)
                        elif v.startswith("'") and v.endswith("'"):
                            processed_values.append(v[1:-1])
                        else:
                            processed_values.append(v)

                    current_batch.append(processed_values)
                    total_rows += 1

                    # Возвращаем батч при достижении размера
                    if len(current_batch) >= batch_size:
                        yield current_batch, total_rows
                        current_batch = []

        # Возвращаем последний неполный батч
        if current_batch:
            yield current_batch, total_rows

    finally:
        file.close()


def create_clickhouse_table(client):
    """Создает таблицу в ClickHouse с соответствующей структурой"""
    create_table_query = """
    CREATE TABLE IF NOT EXISTS report (
        sequenceNumber UInt64,
        senderInfoId Nullable(Int32),
        receiverInfoId Nullable(Int32),
        frequency Nullable(Int64),
        mode Nullable(String),
        source UInt8,
        senderStatus UInt8,
        sNR Nullable(Int8),
        iMD Nullable(Int8),
        flowStartSeconds UInt32,
        ipOriginId Nullable(Int32),
        senderMobileLocator Nullable(String),
        senderDxcc Nullable(Int32),
        receiverDxcc Nullable(Int32),
        band Nullable(String)
    ) ENGINE = MergeTree()
    ORDER BY (flowStartSeconds, sequenceNumber)
    """
    client.execute(create_table_query)


def insert_batch_into_clickhouse(client, batch_data):
    """Вставляет пачку данных в ClickHouse"""
    insert_query = """
    INSERT INTO report (
        sequenceNumber, senderInfoId, receiverInfoId, frequency, mode, source,
        senderStatus, sNR, iMD, flowStartSeconds, ipOriginId, senderMobileLocator,
        senderDxcc, receiverDxcc, band
    ) VALUES
    """

    # Подготавливаем данные для вставки
    prepared_data = []
    for row in batch_data:
        try:
            prepared_row = [
                int(row[0]),  # sequenceNumber
                int(row[1]) if row[1] is not None and row[1] != '' else None,  # senderInfoId
                int(row[2]) if row[2] is not None and row[2] != '' else None,  # receiverInfoId
                int(row[3]) if row[3] is not None and row[3] != '' else None,  # frequency
                row[4],  # mode
                int(row[5]),  # source
                int(row[6]),  # senderStatus
                int(row[7]) if row[7] is not None and row[7] != '' else None,  # sNR
                int(row[8]) if row[8] is not None and row[8] != '' else None,  # iMD
                int(row[9]),  # flowStartSeconds
                int(row[10]) if row[10] is not None and row[10] != '' else None,  # ipOriginId
                row[11],  # senderMobileLocator
                int(row[12]) if row[12] is not None and row[12] != '' else None,  # senderDxcc
                int(row[13]) if row[13] is not None and row[13] != '' else None,  # receiverDxcc
                row[14]  # band
            ]
            prepared_data.append(prepared_row)
        except Exception as e:
            print(f"Ошибка обработки строки {row}: {e}")
            continue

    # Выполняем вставку
    if prepared_data:
        client.execute(insert_query, prepared_data)
        return len(prepared_data)
    return 0


def main():
    # Параметры подключения к ClickHouse
    ch_host = '192.168.88.82'
    ch_port = 9000
    ch_user = 'default'
    ch_password = '+QYTwdOT'
    ch_database = 'default'

    # Путь к файлу дампа MySQL (может быть .sql или .bz2)
    dump_file = 'D:\\PSKReporterLocal\\report-2025-06-01.sql.bz2'
    is_bz2 = dump_file.endswith('.bz2')

    # Размер батча для чтения и обработки
    read_batch_size = 300000

    try:
        # Подключаемся к ClickHouse
        client = clickhouse_driver.Client(
            host=ch_host,
            port=ch_port,
            user=ch_user,
            password=ch_password,
            database=ch_database
        )

        print("Подключение к ClickHouse установлено")

        # Создаем таблицу в ClickHouse
        print("Создание таблицы в ClickHouse...")
        create_clickhouse_table(client)

        # Обрабатываем файл блоками
        print(f"Чтение и обработка файла {dump_file} (BZ2: {'да' if is_bz2 else 'нет'})")
        print(f"Размер блока: {read_batch_size} записей")

        total_rows = 0
        total_inserted = 0
        batch_counter = 0

        for batch, rows_read in read_mysql_dump_in_batches(dump_file, is_bz2, read_batch_size):
            batch_counter += 1
            total_rows = rows_read

            # Вставляем текущий батч
            inserted = insert_batch_into_clickhouse(client, batch)
            total_inserted += inserted

            print(
                f"Блок {batch_counter}: прочитано {len(batch)} строк, вставлено {inserted} строк (всего вставлено {total_inserted})")

        print(f"\nОбработка завершена")
        print(f"Всего прочитано строк: {total_rows}")
        print(f"Всего успешно вставлено: {total_inserted}")
        if total_rows > 0:
            print(f"Процент успешных вставок: {total_inserted / total_rows * 100:.2f}%")

    except Exception as e:
        print(f"Ошибка: {e}")
    finally:
        if 'client' in locals():
            client.disconnect()
            print("Подключение к ClickHouse закрыто")


if __name__ == '__main__':
    main()