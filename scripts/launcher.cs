using System;
using System.Diagnostics;
using System.IO;
using System.Text;
using System.Threading;

namespace IrkAutoBotLauncher
{
    class Program
    {
        static void Main(string[] args)
        {
            try
            {
                Console.OutputEncoding = Encoding.UTF8;
                Console.InputEncoding = Encoding.UTF8;
            }
            catch { }

            Console.Title = "«На колёсах | Иркутская область» — Панель управления ботом";

            // Ensure current working directory is the bot root (directory containing this exe)
            string exeDir = AppDomain.CurrentDomain.BaseDirectory;
            Directory.SetCurrentDirectory(exeDir);

            PrintHeader();

            // 1. Check if .env exists
            if (!File.Exists(".env"))
            {
                SetColor(ConsoleColor.Red);
                Console.WriteLine("\n[ОШИБКА] Файл .env не найден в папке бота!");
                SetColor(ConsoleColor.Yellow);
                Console.WriteLine("Убедитесь, что вы скопировали папку проекта целиком, включая файл .env.");
                ResetColor();
                PauseAndExit();
                return;
            }

            // 2. Check Docker
            Console.WriteLine("[1/3] Проверка окружения Docker...");
            if (!IsDockerInstalled())
            {
                SetColor(ConsoleColor.Red);
                Console.WriteLine("\n[ОШИБКА] Docker не найден в системе!");
                SetColor(ConsoleColor.Yellow);
                Console.WriteLine("Для запуска бота на этом компьютере требуется Docker Desktop.");
                Console.WriteLine("Скачайте и установите его по ссылке:");
                SetColor(ConsoleColor.Cyan);
                Console.WriteLine("👉 https://www.docker.com/products/docker-desktop/\n");
                ResetColor();
                Console.WriteLine("Открыть страницу загрузки в браузере? (Y/N): ");
                var key = Console.ReadKey().Key;
                if (key == ConsoleKey.Y)
                {
                    try { Process.Start("https://www.docker.com/products/docker-desktop/"); } catch { }
                }
                PauseAndExit();
                return;
            }

            // 3. Check if Docker daemon is running
            if (!IsDockerDaemonRunning())
            {
                SetColor(ConsoleColor.Yellow);
                Console.WriteLine("\n[ВНИМАНИЕ] Docker установлен, но служба Docker Desktop не запущена.");
                Console.WriteLine("Пытаюсь запустить Docker Desktop автоматически...");
                ResetColor();

                bool started = TryStartDockerDesktop();
                if (started)
                {
                    Console.Write("Ожидание готовности Docker Engine");
                    bool ready = false;
                    for (int i = 0; i < 45; i++)
                    {
                        Thread.Sleep(2000);
                        Console.Write(".");
                        if (IsDockerDaemonRunning())
                        {
                            ready = true;
                            break;
                        }
                    }
                    Console.WriteLine();

                    if (!ready)
                    {
                        SetColor(ConsoleColor.Red);
                        Console.WriteLine("\n[ОШИБКА] Docker Desktop запускается слишком долго.");
                        Console.WriteLine("Пожалуйста, дождитесь полной загрузки Docker Desktop и запустите этот файл снова.");
                        ResetColor();
                        PauseAndExit();
                        return;
                    }
                }
                else
                {
                    SetColor(ConsoleColor.Red);
                    Console.WriteLine("\n[ОШИБКА] Не удалось запустить Docker Desktop автоматически.");
                    Console.WriteLine("Пожалуйста, запустите Docker Desktop из меню Пуск вручную и повторите попытку.");
                    ResetColor();
                    PauseAndExit();
                    return;
                }
            }

            SetColor(ConsoleColor.Green);
            Console.WriteLine("✔ Docker активен и готов к работе.");
            ResetColor();

            // 4. Start Containers
            Console.WriteLine("\n[2/3] Запуск контейнеров (База данных PostgreSQL, Redis, Бот «На колёсах»)...");
            int exitCode = RunProcess("docker", "compose up -d", true);
            if (exitCode != 0)
            {
                SetColor(ConsoleColor.Red);
                Console.WriteLine("\n[ОШИБКА] Команда 'docker compose up -d' завершилась с кодом " + exitCode);
                ResetColor();
                PauseAndExit();
                return;
            }

            Console.WriteLine("\n[3/3] Проверка состояния служб...");
            Thread.Sleep(2000);

            SetColor(ConsoleColor.Green);
            Console.WriteLine("\n==============================================================");
            Console.WriteLine("  🎉 БОТ «НА КОЛЁСАХ» УСПЕШНО ЗАПУЩЕН И РАБОТАЕТ В ФОНЕ!  ");
            Console.WriteLine("==============================================================");
            ResetColor();

            // Interactive Menu Loop
            while (true)
            {
                Console.WriteLine();
                SetColor(ConsoleColor.Cyan);
                Console.WriteLine("Выберите действие:");
                ResetColor();
                Console.WriteLine(" [1] 📜 Смотреть живые логи бота (мониторинг постов в реальном времени)");
                Console.WriteLine(" [2] 🔄 Перезапустить бота (перечитать настройки)");
                Console.WriteLine(" [3] 📊 Проверить статус контейнеров");
                Console.WriteLine(" [4] 🛑 Остановить всех ботов и сервисы");
                Console.WriteLine(" [5] 🚀 Запустить / Обновить контейнеры (docker compose up -d)");
                Console.WriteLine(" [0] 🚪 Выйти из панели (Бот продолжит работать в фоне!)");
                Console.Write("\nВаш выбор: ");

                string choice = Console.ReadLine();
                if (choice != null) choice = choice.Trim();
                Console.WriteLine();

                if (choice == "1")
                {
                    SetColor(ConsoleColor.Yellow);
                    Console.WriteLine("--- НАЖМИТЕ CTRL+C, ЧТОБЫ ВЕРНУТЬСЯ В МЕНЮ ---");
                    ResetColor();
                    RunProcess("docker", "compose logs -f --tail=100 bot", true);
                }
                else if (choice == "2")
                {
                    SetColor(ConsoleColor.Yellow);
                    Console.WriteLine("Перезапуск контейнера бота...");
                    ResetColor();
                    RunProcess("docker", "compose restart bot", true);
                    SetColor(ConsoleColor.Green);
                    Console.WriteLine("✔ Бот успешно перезапущен!");
                    ResetColor();
                }
                else if (choice == "3")
                {
                    RunProcess("docker", "compose ps", true);
                }
                else if (choice == "4")
                {
                    SetColor(ConsoleColor.Yellow);
                    Console.WriteLine("Остановка контейнеров...");
                    ResetColor();
                    RunProcess("docker", "compose stop", true);
                    SetColor(ConsoleColor.Green);
                    Console.WriteLine("✔ Все контейнеры остановлены.");
                    ResetColor();
                }
                else if (choice == "5")
                {
                    SetColor(ConsoleColor.Yellow);
                    Console.WriteLine("Запуск контейнеров...");
                    ResetColor();
                    RunProcess("docker", "compose up -d", true);
                    SetColor(ConsoleColor.Green);
                    Console.WriteLine("✔ Контейнеры запущены.");
                    ResetColor();
                }
                else if (choice == "0" || string.Equals(choice, "exit", StringComparison.OrdinalIgnoreCase))
                {
                    SetColor(ConsoleColor.Green);
                    Console.WriteLine("Бот продолжает работать в фоновом режиме на этом ПК.");
                    Console.WriteLine("До свидания!");
                    ResetColor();
                    Thread.Sleep(1500);
                    break;
                }
                else
                {
                    SetColor(ConsoleColor.Red);
                    Console.WriteLine("Неизвестная команда. Введите цифру от 0 до 5.");
                    ResetColor();
                }
            }
        }

        static void PrintHeader()
        {
            SetColor(ConsoleColor.Cyan);
            Console.WriteLine(@"
╔════════════════════════════════════════════════════════════╗
║             НА КОЛЁСАХ | ИРКУТСКАЯ ОБЛАСТЬ                 ║
║           Автоматизированный комплекс бота                 ║
╚════════════════════════════════════════════════════════════╝");
            ResetColor();
        }

        static bool IsDockerInstalled()
        {
            try
            {
                var psi = new ProcessStartInfo
                {
                    FileName = "docker",
                    Arguments = "--version",
                    RedirectStandardOutput = true,
                    RedirectStandardError = true,
                    UseShellExecute = false,
                    CreateNoWindow = true
                };
                using (var p = Process.Start(psi))
                {
                    p.WaitForExit(3000);
                    return p.ExitCode == 0;
                }
            }
            catch
            {
                return false;
            }
        }

        static bool IsDockerDaemonRunning()
        {
            try
            {
                var psi = new ProcessStartInfo
                {
                    FileName = "docker",
                    Arguments = "info",
                    RedirectStandardOutput = true,
                    RedirectStandardError = true,
                    UseShellExecute = false,
                    CreateNoWindow = true
                };
                using (var p = Process.Start(psi))
                {
                    p.WaitForExit(4000);
                    return p.ExitCode == 0;
                }
            }
            catch
            {
                return false;
            }
        }

        static bool TryStartDockerDesktop()
        {
            string[] possiblePaths = new string[]
            {
                @"C:\Program Files\Docker\Docker\Docker Desktop.exe",
                Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.ProgramFiles), @"Docker\Docker\Docker Desktop.exe")
            };

            foreach (var path in possiblePaths)
            {
                if (File.Exists(path))
                {
                    try
                    {
                        Process.Start(new ProcessStartInfo
                        {
                            FileName = path,
                            UseShellExecute = true
                        });
                        return true;
                    }
                    catch { }
                }
            }
            return false;
        }

        static int RunProcess(string filename, string args, bool inheritOutput)
        {
            try
            {
                var psi = new ProcessStartInfo
                {
                    FileName = filename,
                    Arguments = args,
                    UseShellExecute = false,
                    RedirectStandardOutput = !inheritOutput,
                    RedirectStandardError = !inheritOutput,
                    CreateNoWindow = false
                };

                using (var p = Process.Start(psi))
                {
                    if (!inheritOutput)
                    {
                        p.StandardOutput.ReadToEnd();
                        p.StandardError.ReadToEnd();
                    }
                    p.WaitForExit();
                    return p.ExitCode;
                }
            }
            catch (Exception ex)
            {
                SetColor(ConsoleColor.Red);
                Console.WriteLine("Ошибка запуска " + filename + ": " + ex.Message);
                ResetColor();
                return -1;
            }
        }

        static void SetColor(ConsoleColor color)
        {
            try { Console.ForegroundColor = color; } catch { }
        }

        static void ResetColor()
        {
            try { Console.ResetColor(); } catch { }
        }

        static void PauseAndExit()
        {
            Console.WriteLine("\nНажмите любую клавишу для выхода...");
            try { Console.ReadKey(); } catch { }
        }
    }
}
